import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tabbycat_client import TabbycatParticipantClient, TabbycatError

SLUG = "kijani"
ROOT = f"/api/v1/tournaments/{SLUG}"


def build_app(adj_key="adjkey123", speaker_key="spkkey456", passcode=None):
    state = {"ballots_posted": [], "feedback_posted": []}

    def guard(request, key):
        auth = request.headers.get("Authorization", "")
        if auth != f"Key {key}":
            raise web.HTTPUnauthorized()
        if passcode is not None and request.headers.get("X-Passcode") != passcode:
            raise web.HTTPUnauthorized()

    routes = web.RouteTableDef()

    @routes.get(ROOT + "/me")
    async def me(request):
        auth = request.headers.get("Authorization", "")
        if auth == f"Key {adj_key}":
            guard(request, adj_key)
            return web.json_response({"adjudicatorId": 7, "name": "Dr Chair"})
        if auth == f"Key {speaker_key}":
            guard(request, speaker_key)
            return web.json_response({
                "speakerId": 3, "name": "Asha Rahman",
                "team": {"short_name": "Alpha", "long_name": "Alpha A", "emoji": "🦁"},
            })
        raise web.HTTPUnauthorized()

    @routes.get(ROOT + "/me/ballots")
    async def get_ballots(request):
        guard(request, adj_key)
        return web.json_response([{"debate": 11, "result": {"sheets": []}}])

    @routes.post(ROOT + "/me/ballots")
    async def post_ballot(request):
        guard(request, adj_key)
        body = await request.json()
        state["ballots_posted"].append(body)
        if body.get("bad"):
            return web.json_response({"result": ["This ballot is missing a score."]}, status=400)
        return web.json_response({"debate": 11, "confirmed": False}, status=201)

    @routes.get(ROOT + "/me/feedback")
    async def get_feedback(request):
        guard(request, speaker_key)
        return web.json_response([{"target": "adjudicator-7"}])

    @routes.post(ROOT + "/me/feedback")
    async def post_feedback(request):
        guard(request, speaker_key)
        body = await request.json()
        state["feedback_posted"].append(body)
        return web.json_response({"id": 99}, status=201)

    app = web.Application()
    app.add_routes(routes)
    return app, state


@pytest.fixture
async def server():
    app, state = build_app()
    srv = TestServer(app)
    await srv.start_server()
    yield srv, state
    await srv.close()


def adj_client(srv, key="adjkey123", passcode=""):
    return TabbycatParticipantClient(f"http://127.0.0.1:{srv.port}", SLUG, key, passcode, allow_insecure=True)


def speaker_client(srv, key="spkkey456"):
    return TabbycatParticipantClient(f"http://127.0.0.1:{srv.port}", SLUG, key, allow_insecure=True)


async def test_identify_an_adjudicator(server):
    srv, _ = server
    c = adj_client(srv)
    try:
        ident = await c.identify()
        assert ident.kind == "adjudicator" and ident.participant_id == 7 and ident.name == "Dr Chair"
        assert ident.team_name == "" and ident.team_emoji == ""
    finally:
        await c.close()


async def test_identify_a_speaker_includes_team_and_emoji(server):
    srv, _ = server
    c = speaker_client(srv)
    try:
        ident = await c.identify()
        assert ident.kind == "speaker" and ident.participant_id == 3 and ident.name == "Asha Rahman"
        assert ident.team_name == "Alpha" and ident.team_emoji == "🦁"
    finally:
        await c.close()


async def test_wrong_key_is_an_auth_error(server):
    srv, _ = server
    c = adj_client(srv, key="totally-wrong")
    try:
        with pytest.raises(TabbycatError) as exc:
            await c.identify()
        assert exc.value.kind == "auth"
    finally:
        await c.close()


async def test_my_ballots_and_submit(server):
    srv, state = server
    c = adj_client(srv)
    try:
        ballots = await c.my_ballots()
        assert ballots == [{"debate": 11, "result": {"sheets": []}}]
        result = await c.submit_ballot(ballots[0])
        assert result == {"debate": 11, "confirmed": False}
        assert state["ballots_posted"] == [ballots[0]]
    finally:
        await c.close()


async def test_submit_ballot_surfaces_tabbycats_validation_message(server):
    srv, _ = server
    c = adj_client(srv)
    try:
        with pytest.raises(TabbycatError) as exc:
            await c.submit_ballot({"bad": True})
        assert exc.value.kind == "badresponse" and "missing a score" in exc.value.message
    finally:
        await c.close()


async def test_feedback_targets_and_submit(server):
    srv, state = server
    c = speaker_client(srv)
    try:
        targets = await c.feedback_targets()
        assert targets == [{"target": "adjudicator-7"}]
        result = await c.submit_feedback({"target": "adjudicator-7", "score": 4})
        assert result == {"id": 99}
        assert state["feedback_posted"] == [{"target": "adjudicator-7", "score": 4}]
    finally:
        await c.close()


async def test_passcode_is_sent_and_checked_when_configured():
    app, _ = build_app(passcode="k3j9m2xx")
    srv = TestServer(app)
    await srv.start_server()
    try:
        ok = TabbycatParticipantClient(f"http://127.0.0.1:{srv.port}", SLUG, "adjkey123", "k3j9m2xx",
                                      allow_insecure=True)
        try:
            ident = await ok.identify()
            assert ident.name == "Dr Chair"
        finally:
            await ok.close()

        bad = TabbycatParticipantClient(f"http://127.0.0.1:{srv.port}", SLUG, "adjkey123", "wrong-code",
                                       allow_insecure=True)
        try:
            with pytest.raises(TabbycatError) as exc:
                await bad.identify()
            assert exc.value.kind == "auth"
        finally:
            await bad.close()
    finally:
        await srv.close()


async def test_no_url_key_is_a_config_error(server):
    srv, _ = server
    with pytest.raises(TabbycatError) as exc:
        TabbycatParticipantClient(f"http://127.0.0.1:{srv.port}", SLUG, "   ", allow_insecure=True)
    assert exc.value.kind == "config"
