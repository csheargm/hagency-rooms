"""The server agent's model picker in My Hagency (static/panel_agents.js drawMine; ADR 0025): while it has focus
only its own card is kept, and the rest of the panel still updates (nightly review: a focused picker froze the
whole panel, since a <select> keeps focus after a choice). Runs the real page in headless Chrome.
Run: .venv/bin/python -m unittest tests.test_trial_picker_focus"""
import tempfile
import unittest
from pathlib import Path

from tests.test_panel_tabs import CHROME, TRIAL_VIEW, chrome, page_file

FOCUS_FLOW = r"""
<script>
const VIEW = __VIEW__;
window.fetch = async (url, o) => ({status: 200, json: async () => String(url).startsWith("console/state") ? VIEW : {result: "ok"}});
try { sessionStorage.setItem("hagency-session", "s"); } catch (e) { /* the page then signs in: the test fails */ }
const h2 = () => [...document.getElementById("agents").querySelectorAll("h2")].map(h => h.textContent);
const trialText = () => document.getElementById("trialmodel").closest("section").textContent;
window.addEventListener("load", () => setTimeout(async () => {
  const pick = document.getElementById("trialmodel"), out = {};
  pick.focus();
  VIEW.agents = [{name: "cx-new", label: "cx-new", remote: false, online: true, connected: true, here: true}];
  VIEW.trial.used = 5;
  await show();
  out.focused = [document.getElementById("trialmodel") === pick, document.activeElement === pick];
  out.h2 = h2();
  out.kept = trialText().includes("Today: 13/20");
  pick.blur();
  await show();
  out.after = [h2(), trialText().includes("Today: 5/20")];
  document.getElementById("result").textContent = JSON.stringify(out);
}, 500));
</script><pre id="result"></pre>"""


@unittest.skipIf(CHROME is None, "Chrome not installed")
class PickerFocus(unittest.TestCase):
    def test_a_focused_model_picker_keeps_its_card_and_the_rest_updates(self):
        on = {**TRIAL_VIEW, "trial": {**TRIAL_VIEW["trial"], "on": True, "used": 13, "models": ["glm-5.3", "gpt-oss:120b"]}}
        with tempfile.TemporaryDirectory() as folder:
            out = chrome(page_file(on, folder, FOCUS_FLOW), str(Path(folder) / "profile"))
        self.assertEqual(out["focused"], [True, True])                    # the picker itself: same node, still focused
        self.assertEqual(out["h2"], ["My agents · 1", "Server agent (free, limited)", "GitHub"])   # the rest: updated
        self.assertTrue(out["kept"])                                       # its card: as it was while focused
        self.assertEqual(out["after"], [out["h2"], True])                  # focus gone: redrawn as usual


if __name__ == "__main__":
    unittest.main()
