import json
import unittest

import run_timings


def at(sec):
    return f"2026-12-14T11:12:{sec:02d}Z"


def event(t, kind, **raw):
    return dict(id=t, created_at=at(t), type=kind, raw=raw)


class TimingTest(unittest.TestCase):
    def test_overlapping_tools_across_pages_do_not_double_count_or_expose_content(self):
        pages = {
            0: [
                event(
                    1,
                    "item.started",
                    item=dict(id="a", tool="Read", arguments={"path": "private"}),
                ),
                event(
                    2,
                    "item.started",
                    item=dict(
                        id="b",
                        tool="mcp__sample-development-browser__run",
                        arguments={"scope": "focus"},
                    ),
                ),
            ],
            2: [
                event(4, "item.completed", item=dict(id="a", result="private")),
                event(
                    5,
                    "item.completed",
                    item=dict(
                        id="b",
                        result=[
                            {
                                "text": json.dumps(
                                    dict(exit_code=2, output_tail="private")
                                )
                            }
                        ],
                    ),
                ),
                event(6, "claude.result", native={"duration_api_ms": 1200}),
            ],
            6: [],
        }

        class Client:
            def workflow_run(self, id):
                return dict(
                    status="completed",
                    steps=[
                        dict(
                            seq=4,
                            node_id="check",
                            created_at=at(0),
                            updated_at=at(8),
                            conversation_id="private",
                            status="completed",
                        )
                    ],
                )

            def events(self, conversation, *, after):
                return pages[after]

        result = run_timings.measure(Client(), "sample")
        self.assertNotIn("private", json.dumps(result))
        (step,) = result["steps"]
        self.assertEqual(step["elapsed_ms"], 8000)
        self.assertEqual(step["tools_ms"], 4000)
        self.assertEqual(step["api_ms"], 1200)
        self.assertEqual(
            step["browser"], [dict(scope="focus", elapsed_ms=3000, exit_code=2)]
        )

    def test_rework_only_charges_for_executed_commands_and_keeps_the_failure(self):
        def tests(seq, header, code, footer=None):
            output = json.dumps(header) + "\nprivate log"
            if footer:
                output += "\n" + json.dumps(dict(fixed_test_timing=footer)) + "\n"
            return dict(
                seq=seq,
                node_id="tests",
                status="completed",
                created_at=at(seq * 10),
                updated_at=at(seq * 10 + 7),
                connector_receipt=dict(exit_code=code, output=output),
            )

        class Client:
            def workflow_run(self, id):
                return dict(
                    status="completed",
                    steps=[
                        tests(1, {"mode": "executed"}, 2),
                        tests(
                            2,
                            {"mode": "executed", "preflight_ms": 282},
                            0,
                            {"command_ms": 5920, "recheck_ms": 13, "arg": "private"},
                        ),
                        tests(
                            3,
                            {
                                "mode": "reused",
                                "original_seq": 2,
                                "fingerprint_ms": 489,
                            },
                            0,
                        ),
                    ],
                )

        result = run_timings.measure(Client(), "sample")
        a, b, c = result["steps"]
        self.assertEqual(a["exit_code"], 2)
        self.assertNotIn("command_ms", a)
        self.assertEqual(b["command_ms"], 5920)
        self.assertEqual(c["original_seq"], 2)
        self.assertNotIn("command_ms", c)
        self.assertNotIn("private", json.dumps(result))

    def test_interrupted_and_resumed_turns_do_not_invent_tool_or_api_costs(self):
        rows = [
            event(1, "item.started", item=dict(id="a", tool="Bash")),
            event(2, "claude.result", native={"duration_api_ms": 750}),
            event(3, "claude.result", native={"duration_api_ms": 1923}),
        ]
        data = run_timings.agent_times(
            rows, run_timings.instant(at(0)), run_timings.instant(at(7))
        )
        self.assertIsNone(data["api_ms"])
        self.assertEqual(data["unfinished_calls"], 1)
        self.assertEqual(data["tool_calls"], 0)

    def test_does_not_report_a_running_step_as_its_final_duration(self):
        class Client:
            def workflow_run(self, id):
                return dict(status="running", steps=[])

        with self.assertRaises(ValueError):
            run_timings.measure(Client(), "sample")

    def test_old_or_cut_receipts_and_unfinished_failures_keep_unknowns(self):
        footer = json.dumps({"fixed_test_timing": {"command_ms": 800}})
        header = json.dumps({"mode": "executed"})
        self.assertEqual(run_timings.regression_times({"output": "old log"}), {})
        partial = {"output": header + "\n" + footer, "log": {"truncated": True}}
        self.assertNotIn("command_ms", run_timings.regression_times(partial))
        bad = {"output": header + "\n" + footer + "\nsource mismatch"}
        self.assertEqual(run_timings.regression_times(bad), {"mode": "executed"})

    def test_page_repetition_stops_without_reporting_the_same_events_twice(self):
        class Client:
            def events(self, conversation, *, after):
                return [event(1, "item.started", item={"tool": "Read", "id": "1"})]

        records = run_timings.events(Client(), "sample")
        next(records)
        with self.assertRaises(ValueError):
            next(records)

    def test_unknown_tool_arguments_and_stale_node_events_do_not_become_timings(self):
        data = run_timings.agent_times(
            [
                event(1, "item.started", item=dict(id="old", tool="Read")),
                event(2, "item.completed", item=dict(id="old")),
                event(
                    4,
                    "item.started",
                    item=dict(
                        id="new",
                        tool="mcp__sample-development-browser__run",
                        arguments="private",
                    ),
                ),
                event(5, "item.completed", item=dict(id="new", result="private")),
            ],
            run_timings.instant(at(3)),
            run_timings.instant(at(6)),
        )
        self.assertEqual(data["tool_calls"], 1)
        self.assertEqual(
            data["browser"], [dict(scope="?", elapsed_ms=1000, exit_code=None)]
        )
