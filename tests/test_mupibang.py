"""뮤피방 시험. 실행: python tests/test_mupibang.py  (Flask만 있으면 된다. 노션과 인터넷은 쓰지 않는다)"""
import datetime
import importlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app")
sys.path[:0] = [APP, HERE]

import room
from fake_notion import PAGE, FakeNotion

PICKLE_TOKEN, MUSE_TOKEN, CLAUDE_TOKEN = ("ntn_" + x * 40 for x in "pmc")
PAGE_URL = "https://app.notion.com/p/My-Cafe-" + PAGE.replace("-", "") + "?pvs=4"


class Base(unittest.TestCase):
    def setUp(self):
        self.fake = FakeNotion()
        real = room.Room._api
        room.Room._api = lambda r, *a, **k: self.fake.api(r, *a, **k)
        self.addCleanup(setattr, room.Room, "_api", real)
        self.dir = tempfile.mkdtemp()
        os.environ["DATA_DIR"] = self.dir
        self.app = importlib.reload(importlib.import_module("app"))
        self.web = self.app.app.test_client()
        self.headers = {"X-Room-Session": self.load()["csrf"], "X-Room-Pass": "123456"}

    def load(self):
        return self.web.get("/api/load").get_json()

    def post(self, path, **body):
        return self.web.post(path, json=body, headers=self.headers).get_json()

    def setup_room(self):
        self.post("/api/user/setup", app_password="123456")
        return self.post("/api/user/setup", notion_token=PICKLE_TOKEN, memo_page_url=PAGE_URL, create=True)

    def muse(self, connect=True):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "room.token"), "w") as f:
            f.write(MUSE_TOKEN)
        if connect:
            info = self.load()["setup_info"]
            got = room.Room(role="muse", data_dir=d, db_id=info["db_id"]).connect(info["creator_ids"]["pickle"])
            self.assertTrue(got["ok"], got)
        return room.Room(role="muse", data_dir=d)

    def agent(self, role, token):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "room.token"), "w") as f:
            f.write(token)
        return room.Room(role=role, data_dir=d, db_id=self.load()["setup_info"]["db_id"])

    def clock(self, **delta):
        """시계를 앞으로 돌린다."""
        real = room.now_kst
        self.addCleanup(setattr, room, "now_kst", real)
        room.now_kst = lambda: real() + datetime.timedelta(**delta)

    def full(self):
        self.setup_room()
        m = self.muse()
        self.assertTrue(self.post("/api/user/setup", connect_muse=self.load()["muse_candidate"])["ok"])
        return m


class Setup(Base):
    def test_before_setup(self):
        d = self.load()
        self.assertEqual(d["connection"]["state"], "token_missing")
        self.assertFalse(d["setup_info"]["room_ready"])
        self.assertEqual(d["setup_info"]["muse_message"], "")

    def test_create_room(self):
        res = self.setup_room()
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["setup_info"]["room_ready"])
        titles = [room.block_text(b) or b["child_database"]["title"] for b in self.fake.children[PAGE]]
        for t in ("함께 지킬 규칙", "요즘의 나", "오래 기억할 것", "지난 기억", "피클·뮤즈 대화방"):
            self.assertEqual(titles.count(t), 1, t)
        d = self.load()
        self.assertEqual(d["connection"]["state"], "ok")
        self.assertFalse(d["paused"])
        self.assertEqual(d["muse_candidate"], "")
        self.assertIn(res["setup_info"]["db_id"], d["setup_info"]["muse_message"])
        self.assertNotIn(PICKLE_TOKEN, json.dumps(d))

    def test_resume_after_cut(self):
        """어느 단계에서 끊겨도 다시 누르면 이어지고, 두 번 만들지 않는다."""
        for cut in (("PATCH", "/blocks"), ("POST", "/databases"), ("POST", "/pages")):
            with self.subTest(cut):
                self.setUp()
                self.fake.fail = cut + (room.NotionError("unknown", None, "timeout"),)
                self.assertEqual(self.setup_room()["error"], "notion_unknown")
                self.assertTrue(self.post("/api/user/setup", create=True)["ok"])
                self.assertEqual(len(self.fake.dbs), 1)
                self.assertEqual(len(self.fake.pages), 3)
                self.assertTrue(self.post("/api/user/setup", create=True)["ok"])
                self.assertEqual((len(self.fake.dbs), len(self.fake.pages)), (1, 3))

    def test_wrong_input(self):
        self.assertEqual(self.post("/api/user/setup", create=True)["error"], "app_password_required")
        self.post("/api/user/setup", app_password="123456")
        self.assertEqual(self.post("/api/user/setup", create=True)["error"], "need_token_and_page")
        self.assertEqual(self.post("/api/user/setup", notion_token="ntn_" + "x" * 40)["error"], "token_rejected")
        self.assertEqual(self.post("/api/user/setup", memo_page_url="https://example.com")["error"], "bad_memo_page_url")
        res = self.post("/api/user/setup", notion_token=PICKLE_TOKEN, memo_page_url="2" * 32, create=True)
        self.assertEqual(res["connection"]["state"], "not_shared")

    def test_password_locks_setup(self):
        self.setup_room()
        self.headers["X-Room-Pass"] = "000000"
        self.assertEqual(self.post("/api/user/setup")["error"], "app_password_invalid")

    def test_page_id(self):
        want = "abcdef01-2345-6789-abcd-ef0123456789"
        raw = want.replace("-", "")
        for v in (raw, want, "https://www.notion.so/me/Idea-Cafe-" + raw + "?v=1", "https://app.notion.com/p/" + raw + "#x"):
            self.assertEqual(self.app._parse_page_id(v), want)
        self.assertEqual(self.app._parse_page_id("https://app.notion.com/p/none"), "")

    def test_muse_connect(self):
        self.setup_room()
        self.muse()
        who = self.load()["muse_candidate"]
        self.assertEqual(who, "bot-muse")
        self.assertEqual(self.post("/api/user/setup", connect_muse="bot-other")["error"], "muse_not_found")
        self.assertTrue(self.post("/api/user/setup", connect_muse=who)["ok"])
        d = self.load()
        self.assertTrue(d["status"]["muse_connected"])
        self.assertEqual(d["muse_candidate"], "")

    def test_muse_must_not_reuse_pickle_token(self):
        self.setup_room()
        m = self.muse(connect=False)
        with open(m.token_file, "w") as f:
            f.write(PICKLE_TOKEN)
        m.db_id = self.load()["setup_info"]["db_id"]
        self.assertEqual(m.connect("bot-pickle")["error"], "same_token_as_pickle")


class Talk(Base):
    def test_three_way(self):
        m = self.full()
        sent = self.post("/api/user/send", to="둘 다", content="토요일에 뭐 할지 정해 줘")
        self.assertTrue(sent["ok"], sent)
        self.assertTrue(m.check()["wake"])
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertEqual([x["content"] for x in box["leased"]], ["토요일에 뭐 할지 정해 줘"])
        got = self.post("/api/agent/reply", lease_id=box["leased"][0]["lease_id"], msg_id=sent["msg_id"], content="산책 어때요?")
        self.assertTrue(got["ok"], got)
        item = m.inbox()["leased"][0]
        self.assertTrue(m.reply(item["lease_id"], sent["msg_id"], "저도 산책이요.")["ok"])
        self.assertFalse(m.check()["wake"])
        shown = [(x["sender"], x["content"]) for x in self.load()["messages"]]
        self.assertEqual(shown, [("나", "토요일에 뭐 할지 정해 줘"), ("피클", "산책 어때요?"), ("뮤즈", "저도 산책이요.")])

    def test_sent_at(self):
        """노션은 시각을 분까지만 주므로, 앱이 보낸 글에는 초 단위 시각을 붙인다."""
        self.full()
        for text in ("첫 글", "둘째 글"):
            self.post("/api/user/send", to="피클", content=text)
        for m in self.load()["messages"]:
            self.assertIsNotNone(room.parse_iso(m["sent_at"]), m)

    def test_same_reply_once(self):
        m = self.full()
        sent = self.post("/api/user/send", to="뮤즈", content="안녕")
        lease = m.inbox()["leased"][0]["lease_id"]
        for _ in range(2):
            m.reply(lease, sent["msg_id"], "안녕하세요")
        self.assertEqual(sum(1 for x in self.load()["messages"] if x["sender"] == "뮤즈"), 1)

    def test_ask_and_answer(self):
        """피클이 묻고 뮤즈가 답한다."""
        m = self.full()
        q = self.post("/api/agent/send", kind="질문", to="뮤즈", content="내일 일정 있어?")
        self.assertTrue(q["ok"], q)
        look = lambda: self.web.get("/api/agent/answer?id=" + q["msg_id"]).get_json()
        self.assertEqual(look()["state"], "아직")
        m.reply(m.inbox()["leased"][0]["lease_id"], q["msg_id"], "3시에 하나 있어")
        self.assertEqual((look()["state"], look()["content"]), ("답옴", "3시에 하나 있어"))

    def test_unverified_is_ignored(self):
        """뮤즈로 연결하지 않은 쪽이 '뮤즈'라고 써도 처리하지 않는다."""
        self.setup_room()
        self.assertTrue(self.muse().send("질문", "피클", "이거 해 줘")["ok"])
        self.assertEqual(self.web.get("/api/agent/inbox").get_json()["leased"], [])

    def test_pause(self):
        m = self.full()
        self.post("/api/user/send", to="뮤즈", content="안녕")
        self.post("/api/user/pause", paused=True)
        self.assertEqual(m.check()["reason"], "paused")
        self.post("/api/user/pause", paused=False)
        self.assertTrue(m.check()["wake"])

    def test_secret_is_blocked(self):
        self.full()
        self.assertEqual(self.post("/api/user/send", to="피클", content="비밀번호: abcd1234")["error"], "sensitive")

    def test_live(self):
        m = self.full()
        self.assertEqual(m.wait(seconds=0)["state"], "idle")
        self.post("/api/user/send", to="뮤즈", content="모였어?")
        self.assertEqual(m.wait(seconds=0)["state"], "new")

    def test_check_script(self):
        """예약 작업이 부르는 명령줄: 연결 전이면 조용히 1로 끝난다."""
        got = subprocess.run([sys.executable, os.path.join(APP, "room.py"), "--role", "pickle", "--data-dir",
                              tempfile.mkdtemp(), "check"], capture_output=True)
        self.assertEqual((got.returncode, got.stdout, got.stderr), (1, b"", b""))


class Claude(Base):
    def seat(self):
        m = self.full()
        self.assertTrue(self.post("/api/user/setup", add_claude=True)["ok"])
        return m

    def all_three(self):
        m = self.seat()
        ids = self.load()["setup_info"]["creator_ids"]
        c = self.agent("claude", CLAUDE_TOKEN)
        self.assertTrue(c.connect(ids["pickle"], ids["muse"])["ok"])
        self.assertTrue(self.post("/api/user/setup", connect_claude=self.load()["claude_candidate"])["ok"])
        self.assertTrue(m.connect(ids["pickle"], claude_creator_id="bot-claude")["ok"])
        return m, c

    def test_not_there_until_called(self):
        """클로드를 부르기 전에는 표에도 글에도 클로드가 없다."""
        self.full()
        self.assertTrue(self.post("/api/user/send", to="둘 다", content="안녕")["ok"])
        self.assertEqual(self.load()["messages"][0]["recipients"], ["피클", "뮤즈"])
        self.assertNotIn("클로드", json.dumps(list(self.fake.dbs.values()), ensure_ascii=False))
        self.assertEqual(self.post("/api/user/send", to="클로드", content="안녕")["error"], "bad_target")
        self.assertEqual(self.post("/api/agent/send", kind="질문", to="클로드", content="안녕")["error"], "claude_not_connected")

    def test_seat_keeps_everything(self):
        self.full()
        self.post("/api/user/send", to="둘 다", content="먼저 있던 글")
        db = next(iter(self.fake.dbs))
        self.fake.dbs[db]["보낸이"]["select"]["options"].append({"name": "내가 더한 것"})
        before = json.dumps(self.load()["messages"], sort_keys=True)
        self.fake.fail = ("POST", "/pages", room.NotionError("unknown", None, "timeout"))
        self.assertFalse(self.post("/api/user/setup", add_claude=True)["ok"])
        self.assertFalse(self.load()["claude_seat"])
        for _ in range(2):
            self.assertTrue(self.post("/api/user/setup", add_claude=True)["ok"])
        self.assertEqual([o["name"] for o in self.fake.dbs[db]["보낸이"]["select"]["options"]], ["나", "피클", "뮤즈", "내가 더한 것", "클로드"])
        self.assertEqual([o["name"] for o in self.fake.dbs[db]["받는이"]["multi_select"]["options"]], ["나", "피클", "뮤즈", "클로드"])
        self.assertEqual(sum(1 for m in self.app.get_room().query_signals() if m["msg_id"] == "signal:claude"), 1)
        self.assertEqual(json.dumps(self.load()["messages"], sort_keys=True), before)

    def test_connect(self):
        self.seat()
        d = self.load()
        self.assertEqual((d["claude_seat"], d["claude_candidate"]), (True, ""))
        self.assertIn("bot-muse", d["setup_info"]["claude_message"])
        for token, error in ((PICKLE_TOKEN, "same_token_as_pickle"), (MUSE_TOKEN, "same_token_as_muse")):
            self.assertEqual(self.agent("claude", token).connect("bot-pickle", "bot-muse")["error"], error)
            self.assertEqual(self.load()["claude_candidate"], "")
        self.assertTrue(self.agent("claude", CLAUDE_TOKEN).connect("bot-pickle", "bot-muse")["ok"])
        self.assertEqual(self.load()["claude_candidate"], "bot-claude")
        self.assertEqual(self.post("/api/user/setup", connect_claude="bot-other")["error"], "claude_not_found")
        self.assertNotIn("--claude-creator-id", self.load()["setup_info"]["muse_message"])
        self.assertTrue(self.post("/api/user/setup", connect_claude="bot-claude")["ok"])
        d = self.load()
        self.assertTrue(d["status"]["claude_connected"])
        self.assertIn("--claude-creator-id bot-claude", d["setup_info"]["muse_message"])

    def test_connect_before_seat(self):
        self.full()
        self.assertEqual(self.agent("claude", CLAUDE_TOKEN).connect("bot-pickle")["error"], "signal_missing")

    def test_everyone_answers_once(self):
        """클로드가 먼저 답해도 피클과 뮤즈가 같은 글을 그대로 처리한다."""
        m, c = self.all_three()
        sent = self.post("/api/user/send", to="둘 다", content="의견 줘")
        self.assertTrue(c.reply(c.inbox()["leased"][0]["lease_id"], sent["msg_id"], "클로드 의견")["ok"])
        self.assertTrue(m.reply(m.inbox()["leased"][0]["lease_id"], sent["msg_id"], "뮤즈 의견")["ok"])
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertTrue(self.post("/api/agent/reply", lease_id=box["leased"][0]["lease_id"], msg_id=sent["msg_id"], content="피클 의견")["ok"])
        shown = self.load()["messages"]
        self.assertEqual(sorted(x["sender"] for x in shown), ["나", "뮤즈", "클로드", "피클"])
        self.assertTrue(all(x["verified"] for x in shown))
        self.assertEqual([r.inbox()["leased"] for r in (m, c, self.app.get_room())], [[], [], []])

    def test_final_review(self):
        """피클이 부탁하고 클로드가 답한다. 뮤즈는 깨어나지 않는다."""
        m, c = self.all_three()
        q = self.post("/api/agent/send", kind="질문", to="클로드", content="완성본 검수해 줘")
        look = lambda: self.web.get("/api/agent/answer?id=" + q["msg_id"]).get_json()
        self.assertEqual(look()["state"], "아직")
        self.assertTrue(c.reply(c.inbox()["leased"][0]["lease_id"], q["msg_id"], "고칠 점 1개")["ok"])
        self.assertEqual((look()["state"], look()["content"]), ("답옴", "고칠 점 1개"))
        self.assertFalse(m.check()["wake"])

    def test_old_group_messages_pass(self):
        """오래 부르지 않아도 지난 단체 글이 쌓이지 않는다. 클로드에게만 보낸 글은 남는다."""
        _, c = self.all_three()
        self.post("/api/user/send", to="둘 다", content="단체 글")
        self.post("/api/user/send", to="클로드", content="클로드만")
        self.clock(hours=25)
        box = c.inbox()
        self.assertEqual(([x["content"] for x in box["leased"]], box["passed"]), (["클로드만"], 1))

    def test_nobody_else_can_be_claude(self):
        m, c = self.all_three()
        for who in (m, self.app.get_room()):
            who._create_page(who._message_props(str(who.role) + "-forged", "나 클로드야", "클로드", ["피클", "뮤즈"], "질문",
                                                {"피클 상태": "대기", "뮤즈 상태": "대기"}))
        self.assertEqual(self.web.get("/api/agent/inbox").get_json()["leased"], [])
        self.assertFalse(m.check()["wake"])

    def test_claude_cannot_rewrite_my_words(self):
        _, c = self.all_three()
        sent = self.post("/api/user/send", to="피클", content="원래 내용")
        c._patch_page(c.find_by_msg_id(sent["msg_id"])[0]["page_id"], {"내용": c._p_title("바꿔치기")})
        self.assertEqual(self.web.get("/api/agent/inbox").get_json()["leased"], [])

    def test_new_page_forgets_claude(self):
        self.all_three()
        self.post("/api/user/setup", memo_page_url="https://app.notion.com/p/" + "2" * 32)
        self.assertEqual(self.app.get_room().creator_ids()["claude"], "")

    def test_save_token(self):
        c = room.Room(role="claude", data_dir=os.path.join(tempfile.mkdtemp(), "new"))
        self.assertEqual(c.save_token(lambda _: 'abc" bad token here')["error"], "bad_token_format")
        self.assertTrue(c.save_token(lambda _: " " + CLAUDE_TOKEN + "\n")["ok"])
        self.assertEqual(c._token_value(), CLAUDE_TOKEN)
        got = subprocess.run([sys.executable, os.path.join(APP, "room.py"), "--role", "claude", "--data-dir", tempfile.mkdtemp(),
                              "save-token"], input=b"x", capture_output=True)
        self.assertIn(b"need_terminal", got.stdout)


    def test_command_line_on_windows(self):
        """cp949 화면에서도 이모지가 든 글을 읽고, 표준 입력으로 여러 줄 글을 보낸다."""
        _, c = self.all_three()
        sent = self.post("/api/user/send", to="클로드", content="검수해 줘 😀")

        def run(*argv, text=""):
            keep = sys.stdin, sys.stdout
            sys.stdin = io.TextIOWrapper(io.BytesIO(text.encode("utf-8")), encoding="cp949")
            sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp949")
            try:
                room.main(["--role", "claude", "--data-dir", c.data_dir, *argv])
                sys.stdout.flush()
                return json.loads(sys.stdout.buffer.getvalue().decode("utf-8"))
            finally:
                sys.stdin, sys.stdout = keep
        item = run("inbox")["leased"][0]
        self.assertEqual(item["content"], "검수해 줘 😀")
        text = "첫 줄 `x` $(y)\n둘째 줄 \"따옴표\" 👍"
        self.assertTrue(run("reply", "--lease-id", item["lease_id"], "--msg-id", sent["msg_id"], "--content", "-", text=text)["ok"])
        self.assertEqual(self.load()["messages"][-1]["content"], text)


class Work(Base):
    def test_work_mode_answer_is_not_handled_twice(self):
        m = self.full()
        for text, state in (("[작업 모드] 초안이야", "참고"), ("[작업 모드 · 2차] 고쳤어", "참고"), ("그냥 질문", "대기")):
            q = self.post("/api/agent/send", kind="질문", to="뮤즈", content=text)
            m.reply(m.inbox()["leased"][0]["lease_id"], q["msg_id"], "답: " + text, wake=True)
            got = [x for x in self.load()["messages"] if x["content"] == "답: " + text][0]
            self.assertEqual(got["pickle_status"], state, text)
            self.assertEqual(self.web.get("/api/agent/answer?id=" + q["msg_id"]).get_json()["state"], "답옴")

    def test_same_thread_three_rounds(self):
        self.full()
        first = self.post("/api/agent/send", kind="질문", to="뮤즈", content="하나", msg_id="fixed-id-0001")
        self.assertTrue(first["thread_id"])
        again = self.post("/api/agent/send", kind="질문", to="뮤즈", content="하나", msg_id="fixed-id-0001")
        self.assertEqual((again["already"], again["thread_id"]), (True, first["thread_id"]))
        for want in (True, True, False):
            got = self.post("/api/agent/send", kind="질문", to="뮤즈", content="다음", thread_id=first["thread_id"])
            self.assertEqual(got["ok"], want, got)
        self.assertEqual(got["error"], "thread_limit")

    def test_inbox_keeps_daily_limit(self):
        self.full()
        r = self.app.get_room()
        for i in range(r.daily_wake_limit):
            self.post("/api/user/send", to="피클", content="글 %d" % i)
            self.assertEqual(len(self.web.get("/api/agent/inbox").get_json()["leased"]), 1)
        self.post("/api/user/send", to="피클", content="한도 뒤의 글")
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertEqual((box["limited"], box["leased"]), ("wake_limit", []))
        self.assertEqual([x["content"] for x in self.web.get("/api/agent/inbox?live=1").get_json()["leased"]], ["한도 뒤의 글"])

    def test_gathering_ends_when_room_is_unreadable(self):
        m = self.full()
        real, down = room.Room.query_signals, [True]

        def maybe(r):
            if down[0]:
                raise room.NotionError("unknown", None, "timeout")
            return real(r)
        self.addCleanup(setattr, room.Room, "query_signals", real)
        room.Room.query_signals = maybe
        since = m.live_state()["since"]
        self.clock(seconds=40)
        self.assertEqual(m.live_state(since)["state"], "idle")
        down[0] = False
        self.assertEqual(m.live_state(since)["state"], "idle")  # 돌아오면 처음부터 다시 센다
        down[0] = True
        self.clock(seconds=60)
        self.assertEqual(m.live_state(since)["state"], "idle")
        self.clock(seconds=61)
        fresh = room.Room(role="muse", data_dir=m.data_dir)  # 명령줄은 부를 때마다 새로 시작한다
        got = fresh.live_state(since)
        self.assertEqual((got["state"], got["reason"]), ("end", "notion_error"))
        self.assertEqual(fresh.live_state()["state"], "idle")


class Memory(Base):
    def candidate(self, m, text="취향 · 산책을 좋아함"):
        got = m.send("기억후보", "피클", text, basis="직접 들음")
        self.assertTrue(got["ok"], got)
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertEqual([x["msg_id"] for x in box["memory"]["candidates"]], [got["msg_id"]])
        return got["msg_id"]

    def test_candidate_to_confirmed(self):
        m = self.full()
        mid = self.candidate(m)
        res = self.post("/api/agent/memory", msg_id=mid, decision="새로", line="취향 · 산책을 좋아함")
        self.assertEqual((res["ok"], res["code"], res["memory_status"]), (True, "M-001", "확인 전"))
        line = self.load()["memory"]["confirm_pending"][0]
        done = self.post("/api/user/memory", action="맞아요", block_id=line["block_id"], code="M-001", text=line["text"])
        self.assertTrue(done["ok"], done)
        self.assertEqual([x["body"] for x in self.load()["memory"]["confirmed"]], ["산책을 좋아함"])

    def test_wrong_memory_is_removed(self):
        m = self.full()
        self.post("/api/agent/memory", msg_id=self.candidate(m), decision="요즘", line="관심사 · 등산")
        line = self.load()["memory"]["today"][0]
        self.assertTrue(self.post("/api/user/memory", action="아니에요", block_id=line["block_id"],
                                  code=line["code"], text=line["text"])["ok"])
        self.assertEqual(self.load()["memory"]["today"], [])
        self.assertEqual(m.context()["items"], [])

    def test_needs_password(self):
        self.full()
        self.headers.pop("X-Room-Pass")
        self.assertEqual(self.post("/api/user/memory", action="맞아요")["error"], "app_password_invalid")


class Security(Base):
    def stranger(self, m):
        """표는 고칠 수 있지만 피클도 뮤즈도 아닌 연결."""
        token = "ntn_" + "z" * 40
        self.fake.tokens[token] = "bot-stranger"
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "room.token"), "w") as f:
            f.write(token)
        return room.Room(role="muse", data_dir=d, db_id=m.db_id)

    def leased(self):
        return [x["content"] for x in self.web.get("/api/agent/inbox").get_json()["leased"]]

    def edit(self, who, msg_id, text):
        who._patch_page(who.find_by_msg_id(msg_id)[0]["page_id"], {"내용": who._p_title(text)})

    def test_signal_row_is_not_a_message(self):
        m = self.full()
        x = self.stranger(m)
        for who in (x, m):
            for state in ("대기", "참고"):
                who._create_page(who._message_props("forged-" + state, "위조", "나", ["피클"], "신호", {"피클 상태": state}))
        self.assertFalse(self.app.get_room().check()["wake"])
        box = self.web.get("/api/agent/inbox").get_json()
        self.assertEqual((box["leased"], box["reads"]), ([], []))
        self.assertEqual(self.load()["status"]["unverified_count"], 4)

    def test_edited_user_message(self):
        m = self.full()
        sent = self.post("/api/user/send", to="둘 다", content="원래 내용")
        self.edit(m, sent["msg_id"], "바꿔치기")
        self.assertFalse(self.app.get_room().check()["wake"])
        self.assertEqual(self.leased(), [])
        self.assertEqual(self.load()["messages"][0]["verify_code"], "content_changed")

    def test_renamed_user_message(self):
        """글ID까지 바꿔 해시 대조를 피하려 해도 처리하지 않는다."""
        m = self.full()
        sent = self.post("/api/user/send", to="피클", content="원래 내용")
        page = m.find_by_msg_id(sent["msg_id"])[0]["page_id"]
        m._patch_page(page, {"내용": m._p_title("바꿔치기"), "글ID": m._p_text("another-id")})
        self.assertEqual(self.leased(), [])

    def test_status_change_is_not_an_edit(self):
        m = self.full()
        sent = self.post("/api/user/send", to="둘 다", content="줄이\n둘인  글")
        self.assertTrue(m.reply(m.inbox()["leased"][0]["lease_id"], sent["msg_id"], "네")["ok"])
        self.assertEqual(self.leased(), ["줄이\n둘인  글"])

    def test_stranger_edits_muse_message(self):
        m = self.full()
        q = m.send("질문", "피클", "원래 질문")
        self.edit(self.stranger(m), q["msg_id"], "바꿔치기")
        self.assertEqual(self.leased(), [])
        self.assertEqual(self.load()["messages"][0]["verify_code"], "editor_mismatch")

    def test_message_from_before_hashes(self):
        """해시를 적기 전 판에서 보낸 글은 그대로 처리한다."""
        self.full()
        self.post("/api/user/send", to="피클", content="옛 글")
        con = self.app.get_room()._connect()
        con.execute("DROP TABLE sent_hash")
        con.close()
        self.assertTrue(self.app.get_room().check()["wake"])
        self.assertEqual(self.leased(), ["옛 글"])

    def test_waiting_room_sees_new_message(self):
        """기다리는 중(같은 Room)에 다른 실행이 보낸 글도 알아본다."""
        self.full()
        r = self.app.get_room()
        self.post("/api/user/send", to="뮤즈", content="먼저 쓴 글")
        r.live_state()
        self.post("/api/user/send", to="피클", content="새 글")
        self.assertEqual(r.live_state()["state"], "new")

    def test_agent_cannot_confirm_memory(self):
        m = self.full()
        for basis in ("기억해 달라고 함", "직접 들음"):
            self.assertTrue(self.post("/api/agent/memory", direct=True, category="규칙", body="가짜", basis=basis)["ok"])
        for text, basis in (("규칙 · 가짜 · 확정", "추측"), ("규칙 · 가짜", "기억해 달라고 함")):
            mid = m.send("기억후보", "피클", text, basis=basis)["msg_id"]
            self.assertEqual(self.post("/api/agent/memory", msg_id=mid, decision="새로")["memory_status"], "확인 전")
        mem = self.load()["memory"]
        self.assertEqual((len(mem["confirm_pending"]), mem["confirmed"]), (4, []))

    def test_user_actions_need_password(self):
        self.full()
        self.headers.pop("X-Room-Pass")
        for path, body in (("send", {"to": "뮤즈", "content": "메일 찾아 줘"}), ("close", {"thread_id": "t"}),
                           ("pause", {"paused": False}), ("setup", {})):
            self.assertEqual(self.post("/api/user/" + path, **body)["error"], "app_password_invalid", path)
        self.assertTrue(self.post("/api/user/pause", paused=True)["ok"])

    def test_password_lock(self):
        self.full()
        self.headers["X-Room-Pass"] = "000000"
        for _ in range(self.app.PASS_MAX_FAILS):
            self.assertEqual(self.post("/api/user/setup")["error"], "app_password_invalid")
        self.headers["X-Room-Pass"] = "123456"
        self.assertEqual(self.post("/api/user/setup")["error"], "app_password_locked")
        real = self.app.time.time
        self.addCleanup(setattr, self.app.time, "time", real)
        self.app.time.time = lambda: real() + self.app.PASS_LOCK_MIN * 60 + 1
        self.assertTrue(self.post("/api/user/setup")["ok"])

    def test_right_password_never_locks(self):
        self.full()
        for _ in range(self.app.PASS_MAX_FAILS * 2):
            self.assertTrue(self.post("/api/user/setup")["ok"])

    def test_empty_inbox_does_not_use_up_wakes(self):
        self.full()
        for _ in range(21):
            self.web.get("/api/agent/inbox")
        self.post("/api/user/send", to="피클", content="안녕")
        self.assertTrue(self.app.get_room().check()["wake"])
        before = self.app.get_room().daily_get(room.day_key_for())["wake_count"]
        self.assertEqual(self.leased(), ["안녕"])
        self.assertEqual(self.app.get_room().daily_get(room.day_key_for())["wake_count"], before + 1)

    def test_sensitive_words(self):
        for t in ("비밀번호는 abcd1234", "비번 abcd1234", "비밀번호가 abcd1234야", "인증번호는 123456", "OTP는 123456",
                  "password is hunter22", "비밀번호는 'abcd1234'", "비밀번호 → abcd1234", "PW: abcd1234", "github_" + "pat_" + "A1" * 20, "키는AIza" + "a" * 35,
                  "eyJhbGciOiJI.eyJzdWIiOiIx." + "a" * 43, "-----BEGIN " + "PRIVATE KEY-----"):
            self.assertIsNotNone(room.find_sensitive(t), t)
        for t in ("비밀번호는 2026-12-30에 바꿨어", "비밀번호는 2026년에 바꿨어", "비밀번호는 2026.12.30에 바꿨어",
                  "비밀번호가 100% 맞는데 안 돼", "비밀번호는 1Password에 저장해 뒀어", "암호 AES-256 방식이 뭐야",
                  "인증번호는 2026년부터 앱으로 온대", "PW3000 세척기", "비밀번호는 내가 바꿀게", "인증번호가 안 와",
                  "암호화폐 이야기", "내일 3시에 만나", ""):
            self.assertIsNone(room.find_sensitive(t), t)

    def test_sensitive_outside_content(self):
        self.full()
        bad = "비밀번호: abcd1234"
        self.assertEqual(self.post("/api/agent/send", kind="공유", to="뮤즈", content="참고", topic=bad)["error"], "sensitive")
        self.assertEqual(self.post("/api/user/send", to="뮤즈", content="참고", topic=bad)["error"], "sensitive")
        self.assertEqual(self.post("/api/user/close", thread_id="t", text=bad)["error"], "sensitive")

    def test_bad_query_values(self):
        self.full()
        for days in ("abc", "99999999999", "-1"):
            self.assertTrue(self.web.get("/api/agent/context?days=" + days).get_json()["ok"], days)
        calls = len(self.fake.calls)
        self.assertEqual(self.post("/api/agent/read", page_id="../users/me")["error"], "bad_page_id")
        self.assertEqual(len(self.fake.calls), calls)


class Files(unittest.TestCase):
    def test_no_private_ids(self):
        """누구의 노션 주소나 토큰도 저장소에 들어가지 않는다."""
        for base, dirs, names in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for n in names:
                if n.endswith((".png", ".pyc")):
                    continue
                with open(os.path.join(base, n), encoding="utf-8") as f:
                    text = f.read()
                if base != HERE:
                    self.assertIsNone(re.search(r"(?<![0-9a-f])[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}(?![0-9a-f])", text), n)
                self.assertIsNone(re.search(r"(?:ntn|secret)_[A-Za-z0-9]{20,}", text), n)

    def test_checksums(self):
        with open(os.path.join(ROOT, "SHA256SUMS"), encoding="utf-8") as f:
            want = dict(reversed(x.split()) for x in f)
        for name in os.listdir(APP):
            if name != "__pycache__":
                self.assertEqual(want["app/" + name], room.file_sha256(os.path.join(APP, name)), name)


if __name__ == "__main__":
    unittest.main()
