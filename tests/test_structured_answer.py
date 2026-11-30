"""A cut-off answer is not an answer (2026-11-30).

Why: the benchmark judge, the memory examiner and the correction judge each asked the model for a structured answer
with an output limit of 400 or 800 tokens, a limit the model's thinking shares. A verdict on eighteen requirements
stopped mid-string; the caller could not parse it and recorded the failure as the thing being judged. A lesson's
trial case was "refused" and the edit the owner had approved returned to his list unchanged, each time he approved
it. One call now serves all three: its limit is generous, and an answer that still hits it is raised by name.
"""
import json
import unittest
from types import SimpleNamespace

from tabularium.learning import regression
from tabularium.models import structured

SCHEMA = {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}


class Client:
    """The part of the API client the call uses: with_options(...).messages.create(...)."""
    def __init__(self, text, stop_reason):
        self.text, self.stop_reason, self.asked = text, stop_reason, []
        self.messages = self

    def with_options(self, **options):
        return self

    def create(self, **request):
        self.asked.append(request)
        return SimpleNamespace(stop_reason=self.stop_reason, usage=SimpleNamespace(input_tokens=10, output_tokens=20),
                               content=[SimpleNamespace(type="thinking", thinking="..."), SimpleNamespace(type="text", text=self.text)])


class StructuredAnswer(unittest.TestCase):
    def test_a_complete_answer_is_returned_with_room_to_think(self):
        client = Client('{"items": []}', "end_turn")
        text, response = structured.answer(client, "model", "system", "prompt", SCHEMA)
        self.assertEqual(json.loads(text), {"items": []})
        self.assertEqual(response.usage.output_tokens, 20)
        asked = client.asked[0]
        self.assertGreaterEqual(asked["max_tokens"], 8000)           # 800 cut a verdict on eighteen requirements
        self.assertEqual(asked["output_config"]["format"]["schema"], SCHEMA)

    def test_an_answer_that_ran_into_the_limit_is_an_error_never_text(self):
        client = Client('{"items": [{"id": "a", "met": true, "reason": "the reply', "max_tokens")
        with self.assertRaises(structured.AnswerCutOff):
            structured.answer(client, "model", "system", "prompt", SCHEMA)

    def test_every_judge_and_examiner_makes_this_call(self):
        """No caller keeps a small limit of its own: the three that did are the three that failed."""
        from pathlib import Path
        package = Path(structured.__file__).resolve().parents[1]
        own = [f"{p.relative_to(package).as_posix()}:{n}" for p in sorted(package.rglob("*.py"))
               if p.name not in ("structured.py", "turn_loop.py")          # this call, and an agent's own turn
               for n, line in enumerate(p.read_text(encoding="utf-8-sig").splitlines(), 1) if "output_config=" in line]
        self.assertEqual(own, [])

    def test_a_grading_the_judge_did_not_complete_is_owed_again_then_recorded(self):
        record, reasons = {}, ["Judge unverified: AnswerCutOff: stopped at the limit"]
        self.assertTrue(regression.grading_owed(record, reasons, now=100))
        self.assertEqual((record["grading"]["attempts"], record["grading"]["after"]), (1, 100 + regression.GRADE_RETRY))
        for _ in range(regression.GRADE_ATTEMPTS - 2):
            self.assertTrue(regression.grading_owed(record, reasons, now=100))
        self.assertFalse(regression.grading_owed(record, reasons, now=100))          # tried enough: now it is recorded
        self.assertEqual(regression.ungraded([{"items": [{"status": "unverified", "reason": reasons[0]},
                                                         {"status": "unverified", "reason": "Artifact unverified: x"},
                                                         {"status": "passed", "reason": "ok"}]}]), reasons)


if __name__ == "__main__":
    unittest.main()
