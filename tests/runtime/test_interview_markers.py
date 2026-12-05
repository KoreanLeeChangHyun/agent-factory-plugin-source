"""Interview question markers in a final answer become question events."""
import runtime_test_home  # noqa: F401
import json
import unittest

from execution.interview import extract_markers


QUESTION = {"id": "interview-1-of-2", "current": 1, "total": 2, "text": "어떤 키로 만들까요?",
            "options": [{"value": "1", "label": "A", "pros": "a+", "cons": "a-"},
                        {"value": "2", "label": "B", "pros": "b+", "cons": "b-"}],
            "recommendedValue": "1", "yesNo": False}
OPEN, CLOSE = "<agent-factory-interview-question>", "</agent-factory-interview-question>"


class InterviewMarkerTest(unittest.TestCase):
    def test_closed_marker_is_removed(self):
        text, events = extract_markers(OPEN + json.dumps(QUESTION, ensure_ascii=False) + CLOSE + "\n이유입니다.")
        self.assertEqual(text, "이유입니다.")
        self.assertEqual(events[0]["question"]["id"], "interview-1-of-2")

    def test_marker_without_close_tag_is_still_a_question(self):
        # A model dropped the close tag and wrote the answer right after the object (2026-12-05, run 4d9dffc4).
        text, events = extract_markers(OPEN + json.dumps(QUESTION, ensure_ascii=False) + " 네, 메시지 잘 받았습니다.\n\n다음 줄")
        self.assertEqual(len(events), 1)
        self.assertEqual(text, "네, 메시지 잘 받았습니다.\n\n다음 줄")

    def test_invalid_marker_stays_as_written(self):
        broken = OPEN + '{"id":"x","current":1}' + CLOSE + " 본문"
        text, events = extract_markers(broken)
        self.assertEqual(events, [])
        self.assertEqual(text, broken)
        unparsed = OPEN + "{not json " + " 본문"
        self.assertEqual(extract_markers(unparsed), (unparsed, []))

    def test_object_split_over_lines_is_not_taken(self):
        split = OPEN + json.dumps(QUESTION, ensure_ascii=False, indent=1) + CLOSE
        self.assertEqual(extract_markers(split)[1], [])


if __name__ == "__main__":
    unittest.main()
