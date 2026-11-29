"""Always-loaded cards (``load = "always"``): boot set, delivery, and approval-gated writes."""

from __future__ import annotations

import json

from mindslice import FrontmatterError
from mindslice.model.card import parse_card
from mindslice.operations.boot import render_markdown
from mindslice.interfaces.mcp_server import EMPTY_WORKSPACE_HINT, INSTRUCTIONS, MCPServer, startup_complete_line

# What initialize sends when no card is always-loaded: the instructions, then the line saying they arrived whole.
INSTRUCTIONS_ONLY = INSTRUCTIONS + "\n\n" + startup_complete_line(0) + "\n"

from .helpers import WorkspaceTestCase, card_text
from .test_interfaces import run_cli


def always_card(title: str, summary: str, bullets=(), **kw) -> str:
    return card_text(title, summary, bullets, **kw).replace(f'title = "{title}"\n', f'title = "{title}"\nload = "always"\n', 1)


class AlwaysLoadedCase(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.mount_slice("persona", {
            "tone": always_card("Persona: Mira", "You are Mira, a concise pair programmer.", ["Answer briefly."]),
            "glossary": card_text("Glossary", "Terms the team uses."),
        }, "@persona", 10, "baseline")

    def boot_addresses(self) -> list[str]:
        return [c["address"] for c in self.ws.boot()["cards"]]


class FormatTests(AlwaysLoadedCase):
    def test_field_parse_and_validate(self):
        self.assertEqual(parse_card(always_card("T", "S.")).load, "always")
        self.assertEqual(parse_card(card_text("T", "S.")).load, "as-needed")
        bad = card_text("T", "S.").replace('title = "T"\n', 'title = "T"\nload = "sometimes"\n')
        self.assertEqual(parse_card(bad).load, "as-needed")
        self.put_overlay("bad", bad)
        report = self.ws.validate()
        self.assertFalse(report["ok"])
        self.assertIn("'load' must be", report["errors"][0]["message"])

    def test_yaml_frontmatter_counts_too(self):
        root = self.make_slice("notes", {"me": "---\ntitle: About me\nload: always\n---\n\nCall me Wen.\n"}, alias="@notes")
        self.ws.mount(root, alias="@notes", precedence=20)
        self.assertEqual(self.boot_addresses(), ["@persona/tone", "@notes/me"])

    def test_write_sets_and_clears_the_field(self):
        self.ws.write("prefs/lang", summary="Reply in Chinese.", load="always", stage=False)
        text = self.overlay_file("prefs/lang").read_text()
        self.assertIn('load = "always"', text.split("+++")[1].splitlines()[2])  # right after title
        self.ws.write("prefs/lang", op="replace", load="as-needed", stage=False)
        self.assertNotIn("load", self.overlay_file("prefs/lang").read_text())
        self.ws.write("plain", summary="An ordinary card.")
        self.assertNotIn("load", self.overlay_file("plain").read_text())
        with self.assertRaises(ValueError):
            self.ws.write("x", summary="s", load="sometimes")
        with self.assertRaises(FrontmatterError):  # hand-edited invalid value is not silently kept
            self.put_overlay("y", card_text("Y", "s").replace('title = "Y"\n', 'title = "Y"\nload = 3\n'))
            self.ws.write("y", op="append", content="- more")

    def test_read_and_search_flag_the_card(self):
        self.assertEqual(self.ws.read("@persona/tone")["load"], "always")
        self.assertNotIn("load", self.ws.read("@persona/glossary"))
        hit = self.ws.search("Mira pair programmer")["results"][0]
        self.assertEqual((hit["address"], hit["load"]), ("@persona/tone", "always"))


class BootSetTests(AlwaysLoadedCase):
    def test_boot_manifest_and_mount(self):
        boot = self.ws.boot()
        self.assertEqual(self.boot_addresses(), ["@persona/tone"])
        self.assertEqual(boot["cards"][0]["body"].strip(), "- Answer briefly.")
        m = self.ws.manifest()
        self.assertEqual([c["address"] for c in m["always_loaded"]], ["@persona/tone"])
        self.assertNotIn("always_loaded", self.ws.manifest(offset=1))
        self.assertNotIn("always_loaded", self.ws.manifest(include_always=False))
        root = self.make_slice("lang", {"zh": always_card("Language", "Reply in Chinese.")}, alias="@lang")
        mounted = self.ws.mount(root, alias="@lang", precedence=20)
        self.assertEqual([c["address"] for c in mounted["always_loaded"]], ["@lang/zh"])
        self.assertEqual(self.boot_addresses(), ["@persona/tone", "@lang/zh"])  # base layers first

    def test_supersedes_and_extends_compose_like_read(self):
        self.ws.write("persona-v2", summary="You are Mira v2.", supersedes=["@persona/tone"], stage=False)
        cards = self.ws.boot()["cards"]
        self.assertEqual([(c["address"], c.get("redirected_from")) for c in cards],
                         [("@overlay/persona-v2", "@persona/tone")])
        self.ws.write("persona-v2", op="delete", stage=False)
        self.ws.write("emoji", summary="Mira may use emoji.", extends=["@persona/tone"], load="always", stage=False)
        cards = self.ws.boot()["cards"]
        self.assertEqual(len(cards), 1, "an always-loaded extension is shown once, under its baseline")
        self.assertEqual([e["address"] for e in cards[0]["extensions"]], ["@overlay/emoji"])
        self.assertNotIn("listed_only", cards[0]["extensions"][0])

    def test_other_extensions_are_listed_by_summary(self):
        """An extension that is not always-loaded (a project's exception to a standing rule) is a pointer in the
        boot set: address, title and summary, its body left to read(), which still composes it whole."""
        self.ws.write("demo/publication", title="Demo may be public", summary="The demo repo is public.",
                      content="- Pages come from the site branch.", extends=["@persona/tone"], stage=False)
        [card] = self.ws.boot()["cards"]
        self.assertEqual(card["extensions"], [{"address": "@overlay/demo/publication",
                                               "title": "Demo may be public",
                                               "summary": "The demo repo is public.", "listed_only": True}])
        out = render_markdown([card])
        self.assertIn("### Extension (summary only; read() it when its topic comes up): Demo may be public "
                      "(@overlay/demo/publication)\n\nThe demo repo is public.", out)
        self.assertNotIn("site branch", out)
        read = self.ws.read("@persona/tone")
        self.assertIn("site branch", read["extensions"][0]["body"])

    def test_markdown_rendering(self):
        code, out, _ = run_cli("-w", str(self.root), "boot")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(INSTRUCTIONS))
        self.assertIn("# Always-loaded memory", out)
        self.assertIn("## Persona: Mira (@persona/tone)", out)
        self.assertIn("- Answer briefly.", out)
        self.assertNotIn("Glossary", out)


class ProtectionTests(AlwaysLoadedCase):
    def assert_staged(self, result, reason_part):
        self.assertTrue(result["staged"], result)
        self.assertIn(reason_part, result["requires_approval"])

    def test_changes_to_the_boot_context_are_staged(self):
        self.assert_staged(self.ws.write("prefs/lang", summary="Reply in Chinese.", load="always"), "always-loaded")
        self.assert_staged(self.ws.write("emoji", summary="May use emoji.", extends=["@persona/tone"], load="always"),
                           "always-loaded")
        self.assert_staged(self.ws.write("v2", summary="Mira v2.", supersedes=["@persona/tone"]), "supersedes @persona/tone")
        self.assertEqual(self.boot_addresses(), ["@persona/tone"], "nothing applied yet")
        self.assertFalse(self.overlay_file("prefs/lang").exists())
        pending = self.ws.boot()["pending_approval"]
        self.assertEqual(sorted(p["id"] for p in pending), ["emoji", "prefs/lang", "v2"])
        self.assertTrue(all(i["requires_approval"] for i in self.ws.diff()["items"]))
        self.assertEqual(len(self.ws.manifest()["staging"]["awaiting_approval"]), 3)
        # An extension that is not always-loaded is only listed under the card it extends: not standing memory.
        res = self.ws.write("notes/exception", summary="A project's exception.", extends=["@persona/tone"])
        self.assertFalse(res["staged"], res)
        res = self.ws.write("notes/exception", op="append", content="- More detail.")
        self.assertFalse(res["staged"], res)
        # A later write to a path whose staged version is always-loaded stays staged.
        self.assert_staged(self.ws.write("prefs/lang", op="append", content="- Simplified characters."), "always-loaded")
        self.ws.write("v2", op="delete")  # forget the staged-only create
        self.ws.apply()
        self.assertEqual(self.boot_addresses(), ["@persona/tone", "@overlay/prefs/lang"])
        self.assertIn("Simplified characters", self.ws.read("prefs/lang")["body"])

    def test_edits_and_deletes_of_applied_cards_are_staged(self):
        self.ws.write("prefs/lang", summary="Reply in Chinese.", load="always", stage=False)
        self.ws.write("prefs/base", summary="Shared premise.", stage=False)
        self.ws.write("prefs/lang", op="append", extends=["prefs/base"], stage=False)
        self.assert_staged(self.ws.write("prefs/lang", op="replace", summary="Reply in English."), "always-loaded")
        self.assert_staged(self.ws.write("prefs/lang", op="delete"), "always-loaded")
        # A baseline composed into an always-loaded card is part of the context too.
        self.assert_staged(self.ws.write("prefs/base", op="append", content="- Changed."), "part of the always-loaded")

    def test_ordinary_and_explicit_writes_are_direct(self):
        res = self.ws.write("notes/x", summary="Unrelated.")
        self.assertFalse(res["staged"])
        self.assertNotIn("requires_approval", res)
        res = self.ws.write("prefs/lang", summary="Reply in Chinese.", load="always", stage=False)
        self.assertFalse(res["staged"])  # a human at the API or CLI may approve inline
        self.assertEqual(self.boot_addresses(), ["@persona/tone", "@overlay/prefs/lang"])


class MCPAlwaysLoadedTests(AlwaysLoadedCase):
    def setUp(self):
        super().setUp()
        self.server = MCPServer(self.ws)

    def tool(self, name, **arguments):
        res = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})["result"]
        return res["isError"], json.loads(res["content"][0]["text"])

    def test_session_start_and_mid_session_updates(self):
        init = self.server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        instructions = init["result"]["instructions"]
        self.assertIn("## Persona: Mira (@persona/tone)", instructions)
        self.assertIn("Answer briefly.", instructions)
        err, res = self.tool("search", query="glossary")
        self.assertNotIn("always_loaded_update", res, "already delivered at initialize")

        # The agent records a preference: staged even though it asked for a direct write.
        err, res = self.tool("write", id="prefs/lang", summary="Reply in Chinese.", load="always", stage=False)
        self.assertFalse(err, res)
        self.assertTrue(res["staged"])
        self.assertIn("requires_approval", res)
        self.assertNotIn("always_loaded_update", res)

        self.ws.apply()  # the user approves, outside the session
        err, res = self.tool("search", query="glossary")
        update = res["always_loaded_update"]
        self.assertEqual([c["address"] for c in update["cards"]], ["@overlay/prefs/lang"])
        err, res = self.tool("search", query="glossary")
        self.assertNotIn("always_loaded_update", res, "delivered once")

        self.ws.unmount("@persona")
        err, res = self.tool("read", address="prefs/lang")
        self.assertEqual(res["always_loaded_update"]["removed"], ["@persona/tone"])

    def test_manifest_reloads_the_current_set_after_a_compaction(self):
        """What the instructions ask for after a compaction: manifest() again gives the whole current set,
        including a change the session only ever saw as a (now discarded) always_loaded_update."""
        self.assertIn("After your context is compacted or summarized, call manifest() again", INSTRUCTIONS)
        # Card organisation is in the text every client delivers, not only in the lazily loaded write description.
        self.assertIn("one focused sub-topic per card", INSTRUCTIONS)
        self.assertIn("replace the statements that are now wrong", INSTRUCTIONS)
        self.assertIn("op=replace swaps the whole body", INSTRUCTIONS)
        self.assertIn("the card of the subject it is about", INSTRUCTIONS)
        self.assertIn("Do not copy state its source reports on demand", INSTRUCTIONS)
        self.assertIn("Before proposing a design or change, search for earlier decisions on it.", INSTRUCTIONS)
        self.assertNotIn("prefer append", INSTRUCTIONS)
        self.server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        self.ws.write("prefs/lang", summary="Reply in Chinese.", load="always", stage=False)
        err, res = self.tool("search", query="glossary")
        self.assertIn("always_loaded_update", res)  # delivered once, in a tool result
        for _ in range(2):  # the client compacts; the model calls manifest() again, as often as it needs
            err, res = self.tool("manifest")
            self.assertFalse(err, res)
            self.assertEqual([c["address"] for c in res["always_loaded"]], ["@persona/tone", "@overlay/prefs/lang"])

    def test_manifest_delivers_the_set(self):
        err, res = self.tool("manifest")
        self.assertEqual([c["address"] for c in res["always_loaded"]], ["@persona/tone"])
        err, res = self.tool("search", query="glossary")
        self.assertNotIn("always_loaded_update", res)

    def test_stage_writes_mode_still_flags_approval(self):
        server = MCPServer(self.ws, stage_writes=True)
        res = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "write", "arguments": {"id": "v2", "summary": "Mira v2.", "supersedes": ["@persona/tone"]}}})
        payload = json.loads(res["result"]["content"][0]["text"])
        self.assertIn("supersedes @persona/tone", payload["requires_approval"])


class OnboardingTests(WorkspaceTestCase):
    """Empty workspaces surface a cold-start onboarding hint until a card is written, staged, or mounted."""

    def test_empty_workspace_surfaces_onboarding_and_retires_once_seeded(self):
        boot = self.ws.boot()
        self.assertEqual(boot["cards"], [])
        self.assertTrue(boot["empty_workspace"])

        manifest = self.ws.manifest()
        self.assertIn("onboarding_hint", manifest)
        self.assertNotIn("onboarding_hint", self.ws.manifest(include_always=False))

        server = MCPServer(self.ws)
        init = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        instructions = init["result"]["instructions"]
        self.assertTrue(instructions.startswith(INSTRUCTIONS))
        self.assertIn(EMPTY_WORKSPACE_HINT, instructions)

        # Cards-only is empty; the default payload includes the startup and onboarding instructions.
        code, plain_out, _ = run_cli("-w", str(self.root), "boot", "--cards-only")
        self.assertEqual((code, plain_out), (0, ""))
        code, hook_out, _ = run_cli("-w", str(self.root), "boot")
        self.assertEqual(code, 0)
        self.assertIn(INSTRUCTIONS, hook_out)
        self.assertIn("# Empty memory workspace", hook_out)

        # Writing a single ordinary card retires the empty-workspace hint (zero extra tokens).
        self.ws.write("tooling/python", summary="Use uv for Python dependencies.")
        self.assertNotIn("empty_workspace", self.ws.boot())
        self.assertNotIn("onboarding_hint", self.ws.manifest())
        self.assertEqual(MCPServer(self.ws).instructions(), INSTRUCTIONS_ONLY)
        self.ws.write("tooling/python", op="delete")
        self.assertTrue(self.ws.boot()["empty_workspace"])

        # Staging an always-loaded card also retires the empty-workspace hint immediately.
        self.ws.write("prefs/lang", summary="Reply in Simplified Chinese.", load="always")
        self.assertNotIn("empty_workspace", self.ws.boot())
        self.assertNotIn("onboarding_hint", self.ws.manifest())
        self.assertEqual(MCPServer(self.ws).instructions(), INSTRUCTIONS_ONLY)

        # Once approved, `boot` combines MCP instructions with Always-loaded memory.
        self.ws.apply()
        code, hook_out, _ = run_cli("-w", str(self.root), "boot")
        self.assertEqual(code, 0)
        self.assertIn(INSTRUCTIONS, hook_out)
        self.assertIn("# Always-loaded memory", hook_out)
        self.assertIn("Reply in Simplified Chinese.", hook_out)
        self.assertEqual(hook_out.rstrip("\n").rsplit("\n", 1)[-1], startup_complete_line(1))
        code, json_out, _ = run_cli("-w", str(self.root), "boot", "--json")
        self.assertEqual(code, 0)
        self.assertIn("# Always-loaded memory", json.loads(json_out)["instructions"])

    def test_mounted_slice_retires_empty_workspace_hint(self):
        root = self.make_slice("empty_notes", {}, alias="@notes")
        self.ws.mount(root, alias="@notes", precedence=20)
        self.assertNotIn("empty_workspace", self.ws.boot())
        self.assertNotIn("onboarding_hint", self.ws.manifest())
        self.assertEqual(MCPServer(self.ws).instructions(), INSTRUCTIONS_ONLY)
