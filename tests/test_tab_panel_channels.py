import types

import pytest

import tab_panel_channels as tpc
from tests.fakes import FakeConfig, FakeGuild


class FakeMember:
    def __init__(self, uid):
        self.id = uid
        self.mention = f"<@{uid}>"


class _AsyncRecorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.calls[-1]


class _FakeInteraction:
    def __init__(self, user, guild):
        self.user = user
        self.guild = guild
        self.response = types.SimpleNamespace(send_message=_AsyncRecorder(), send_modal=_AsyncRecorder())


def last_message(i):
    return i.response.send_message.calls[-1][0][0]


# ── ensure_tab_panel ──────────────────────────────────────────────────────────

async def test_ensure_tab_panel_creates_one_category_and_both_channels():
    g = FakeGuild()
    ballot_ch, feedback_ch = await tpc.ensure_tab_panel(g)
    cats = [c for c in g.channels if c.kind == "category"]
    assert len(cats) == 1 and cats[0].name == tpc.CAT_TAB
    assert ballot_ch.name == tpc.CH_BALLOT and feedback_ch.name == tpc.CH_FEEDBACK
    assert len(ballot_ch.messages) == 1 and isinstance(ballot_ch.messages[0].view, tpc.SubmitBallotView)
    assert len(feedback_ch.messages) == 1 and isinstance(feedback_ch.messages[0].view, tpc.SubmitFeedbackView)


async def test_ensure_tab_panel_is_idempotent():
    g = FakeGuild()
    await tpc.ensure_tab_panel(g)
    await tpc.ensure_tab_panel(g)                                  # e.g. reconnecting Tabbycat later
    cats = [c for c in g.channels if c.kind == "category"]
    assert len(cats) == 1
    ballot_ch = next(c for cat in cats for c in cat.text_channels if c.name == tpc.CH_BALLOT)
    assert len(ballot_ch.messages) == 1                             # button not reposted


# ── ballot: chair-only enforcement ───────────────────────────────────────────

async def test_ballot_button_without_a_link(monkeypatch):
    import tabbycat_links
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(None))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitBallotView().submit_btn.callback(i)
    assert "/t action:link" in last_message(i)


async def test_ballot_button_with_nothing_waiting(monkeypatch):
    import tabbycat_links

    class Client:
        async def my_ballots(self):
            return []
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(Client()))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitBallotView().submit_btn.callback(i)
    assert "no ballot waiting" in last_message(i)


async def test_ballot_button_refuses_a_panellist(monkeypatch):
    import tabbycat_links

    class Client:
        async def my_ballots(self):
            return [{"debate": 11, "score": 1}]
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(Client()))
    monkeypatch.setattr(tabbycat_links, "get_link",
                       _const_async({"kind": "adjudicator", "participant_id": 2}))      # panellist, not chair=1
    monkeypatch.setattr(tpc, "_is_chair_of", _const_async(False))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitBallotView().submit_btn.callback(i)
    assert "Only the chair" in last_message(i)


async def test_ballot_button_lets_the_chair_through_to_the_modal(monkeypatch):
    import tabbycat_links

    class Client:
        async def my_ballots(self):
            return [{"debate": 11, "score": 1}]
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(Client()))
    monkeypatch.setattr(tabbycat_links, "get_link",
                       _const_async({"kind": "adjudicator", "participant_id": 1}))
    monkeypatch.setattr(tpc, "_is_chair_of", _const_async(True))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitBallotView().submit_btn.callback(i)
    assert len(i.response.send_modal.calls) == 1
    tpc._sessions.pop(m.id, None)


# ── feedback: everyone, single or multiple targets ───────────────────────────

async def test_feedback_button_without_a_link(monkeypatch):
    import tabbycat_links
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(None))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitFeedbackView().submit_btn.callback(i)
    assert "/t action:link" in last_message(i)


async def test_feedback_button_with_nothing_owing(monkeypatch):
    import tabbycat_links

    class Client:
        async def feedback_targets(self):
            return []
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(Client()))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitFeedbackView().submit_btn.callback(i)
    assert "no feedback owing" in last_message(i)


async def test_feedback_button_with_one_target_skips_straight_to_a_modal(monkeypatch):
    import tabbycat_links

    class Client:
        async def feedback_targets(self):
            return [{"name": "Dr Chair", "score": 3}]
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(Client()))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitFeedbackView().submit_btn.callback(i)
    assert len(i.response.send_modal.calls) == 1
    tpc._sessions.pop(m.id, None)


async def test_feedback_button_with_several_targets_offers_a_choice(monkeypatch):
    import tabbycat_links

    class Client:
        async def feedback_targets(self):
            return [{"name": "Dr Chair", "score": 3}, {"name": "Panel One", "score": 4}]
    monkeypatch.setattr(tabbycat_links, "client_for", _const_async(Client()))
    g, m = FakeGuild(), FakeMember(55)
    i = _FakeInteraction(m, g)
    await tpc.SubmitFeedbackView().submit_btn.callback(i)
    assert "Who is this feedback for" in last_message(i)
    view = i.response.send_message.calls[-1][1]["view"]
    select = view.children[0]
    assert [o.label for o in select.options] == ["Dr Chair", "Panel One"]


def _const_async(value):
    async def _f(*args, **kwargs):
        return value
    return _f
