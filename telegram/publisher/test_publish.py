import copy
import datetime as dt
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock
import publish as p


def post(id=37, time="10:00", **fields):
    return dict(id=id, date="2026-12-27", time=time, title="Тест", body="Текст",
                photo_file="images/test.jpg", status="pending", **fields)


def at(time):
    return dt.datetime.fromisoformat("2026-12-27T" + time + "+03:00")


class PublicationTests(unittest.TestCase):
    def test_due_before_and_at_ten(self):
        a = post()
        self.assertEqual(p.select_due([a], at("09:59:59")), [])
        self.assertEqual(p.select_due([a], at("10:00:00")), [a])
        self.assertEqual(p.select_due([a], at("00:01"), "37"), [])

    def test_manual_filter_and_oldest(self):
        a, b = post(37, "09:00"), post(38, "10:00")
        self.assertEqual(p.select_due([b, a], at("10:01")), [a, b])
        self.assertEqual(p.select_due([b, a], at("10:01"), "38"), [b])

    def test_unknown_attempt_never_reselected(self):
        a = post()
        a["status"] = "publishing"
        self.assertEqual(p.select_due([a], at("12:00")), [])
        a["status"] = "published"
        a["media_state"] = "publishing"
        self.assertEqual(p.select_due([a], at("12:00")), [])

    def test_success_reserve_before_send_and_telegram_timestamp(self):
        a = post()
        stored = []
        def record(posts, msg):
            stored.append(copy.deepcopy(posts))
        def send(*_):
            self.assertEqual(stored[-1][0]["status"], "publishing")
            return {"ok": True, "result": {"message_id": 123, "date": int(at("10:03:18").timestamp())}}
        with patch.object(p, "persist", side_effect=record), patch.object(p, "send", side_effect=send):
            p.publish_one([a], a, None, "fake", "@MedFitnes")
        self.assertEqual(stored[-1][0]["status"], "published")
        self.assertEqual(a["published_at"], "2026-12-27T10:03:18+03:00")
        self.assertEqual(a["message_id"], 123)

    def test_no_send_if_reservation_push_fails(self):
        a = post()
        with patch.object(p, "persist", side_effect=subprocess.CalledProcessError(1, "git")), patch.object(p, "send") as send:
            with self.assertRaises(subprocess.CalledProcessError):
                p.publish_one([a], a, None, "fake", "@MedFitnes")
            send.assert_not_called()

    def test_ambiguous_network_result_preserves_reservation(self):
        a = post()
        with patch.object(p, "persist") as save, patch.object(p, "send", side_effect=TimeoutError):
            with self.assertRaises(SystemExit):
                p.publish_one([a], a, None, "fake", "@MedFitnes")
        self.assertEqual(a["status"], "publishing")
        self.assertEqual(save.call_count, 1)

    def test_429_retries_after_delay(self):
        a = post()
        with patch.object(p, "persist"), patch.object(p, "send", return_value={
            "ok": False, "error_code": 429, "parameters": {"retry_after": 120}
        }):
            with self.assertRaises(SystemExit):
                p.publish_one([a], a, None, "fake", "@MedFitnes")
        self.assertEqual(a["status"], "pending")
        retry = dt.datetime.fromisoformat(a["retry_after"])
        self.assertEqual(p.select_due([a], retry - dt.timedelta(seconds=1)), [])
        self.assertEqual(p.select_due([a], max(retry, p.due_time(a))), [a])

    def test_definite_permanent_error_blocks(self):
        a = post()
        with patch.object(p, "persist"), patch.object(p, "send", return_value={"ok": False, "error_code": 403}):
            with self.assertRaises(SystemExit):
                p.publish_one([a], a, None, "fake", "@MedFitnes")
        self.assertEqual(a["status"], "blocked")
        self.assertEqual(a["error_code"], 403)

    def test_missing_reliable_timestamp_stays_reserved(self):
        a = post()
        with patch.object(p, "persist"), patch.object(p, "send", return_value={"ok": True, "result": {"message_id": 4}}):
            with self.assertRaises(SystemExit):
                p.publish_one([a], a, None, "fake", "@MedFitnes")
        self.assertEqual(a["status"], "publishing")

    def test_attachment_retry_does_not_resend_card(self):
        a = post()
        a.update(status="published", message_id=4, media_state="pending")
        with patch.object(p, "persist"), patch.object(p, "send") as send, patch.object(p, "send_media", return_value={
            "ok": True, "result": {"message_id": 5, "date": int(at("10:06").timestamp())}
        }):
            p.publish_one([a], a, ("audio", Path("fake")), "fake", "@MedFitnes")
            send.assert_not_called()
        self.assertEqual(a["media_message_id"], 5)
        self.assertEqual(a["media_state"], "published")

    def test_card_record_preserved_when_attachment_is_uncertain(self):
        a = post()
        stored = []
        with patch.object(p, "persist", side_effect=lambda posts, msg: stored.append(copy.deepcopy(posts))), patch.object(
            p, "send", return_value={"ok": True, "result": {"message_id": 4, "date": int(at("10:06").timestamp())}}
        ), patch.object(p, "send_media", side_effect=TimeoutError):
            with self.assertRaises(SystemExit):
                p.publish_one([a], a, ("video", Path("fake")), "fake", "@MedFitnes")
        self.assertEqual(stored[-1][0]["status"], "published")
        self.assertEqual(stored[-1][0]["media_state"], "publishing")
        self.assertEqual(stored[-1][0]["message_id"], 4)

    def test_preflight_blocks_missing_image(self):
        with tempfile.TemporaryDirectory() as d, patch.object(p, "TELEGRAM", Path(d)):
            with self.assertRaises(SystemExit):
                p.preflight(post())

    def test_real_git_concurrent_reservation_only_one_wins(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            remote = root / "remote.git"
            first, second = root / "first", root / "second"
            def git(*args):
                return subprocess.run(["git", *map(str, args)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git("init", "--bare", "--initial-branch=main", remote)
            git("clone", remote, first)
            f = first / "telegram/schedule/posts.json"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps([post()]))
            git("-C", first, "add", ".")
            git("-C", first, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "initial")
            git("-C", first, "push", "origin", "main")
            git("clone", remote, second)
            a, b = post(), post()
            result = {"ok": True, "result": {"message_id": 55, "date": int(at("10:01").timestamp())}}
            # Запускаем конкурента внутри send первой копии: remote содержит
            # только reservation, подтверждение ещё не отправлено.
            def first_send(*args):
                with patch.object(p, "TELEGRAM", second / "telegram"), patch.object(p, "POSTS", second / "telegram/schedule/posts.json"), patch.object(p, "send") as send:
                    with self.assertRaises(subprocess.CalledProcessError):
                        p.publish_one([b], b, None, "fake", "@MedFitnes")
                    send.assert_not_called()
                self.assertNotEqual(a["attempt_id"], b["attempt_id"])
                return result
            with patch.object(p, "TELEGRAM", first / "telegram"), patch.object(p, "POSTS", f), patch.object(p, "send", side_effect=first_send) as send:
                p.publish_one([a], a, None, "fake", "@MedFitnes")
                self.assertEqual(send.call_count, 1)
            remote_state = git("--git-dir", remote, "show", "main:telegram/schedule/posts.json").stdout
            self.assertEqual(json.loads(remote_state)[0]["message_id"], 55)


if __name__ == "__main__":
    unittest.main()
