"""The private service's root address: a refusal stays a refusal, and no page answers there."""
import pytest

pytest.importorskip('fastapi')
from claudlobby.plane.owner_access import SESSION_SECONDS
from tests.test_plane_owner_browser import browser, _pair_locally, _post


@pytest.mark.parametrize('method', ['GET', 'HEAD'])
@pytest.mark.parametrize('expired', [False, True])
def test_root_without_current_session_is_a_plain_refusal(browser, method, expired):
    _, client, store, _, clock = browser
    if expired:
        _pair_locally(client, store)
        assert _post(client, 'login').status_code == 200
        clock[0] += SESSION_SECONDS
    response = client.request(method, '/?next=https://other.example.test', follow_redirects=False)
    assert response.status_code == 403
    assert 'location' not in response.headers and 'set-cookie' not in response.headers
    assert response.headers['cache-control'] == 'no-store'
    if method == 'GET':
        assert response.json()['state'] == 'denied'
    assert client.get('/api/tasks').status_code == 403


def test_a_session_finds_no_page(browser):
    _, client, store, _, _ = browser
    _pair_locally(client, store)
    assert _post(client, 'login').status_code == 200
    assert client.get('/api/tasks').status_code == 200
    for path in ['/', '/index.html', '/app.js', '/api-client.js']:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 404 and response.headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('headers', [{'Host': 'other.example.test'},
    {'Origin': 'https://other.example.test'}])
def test_root_boundary_refusal_is_never_redirected(browser, headers):
    _, client, _, _, _ = browser
    response = client.get('/', headers=headers, follow_redirects=False)
    assert response.status_code == 403 and 'location' not in response.headers


def test_root_unavailable_authority_is_not_a_signout_redirect(browser):
    _, client, store, _, _ = browser
    _pair_locally(client, store)
    assert _post(client, 'login').status_code == 200
    store.path.unlink()
    response = client.get('/', follow_redirects=False)
    assert response.status_code == 503 and 'location' not in response.headers
    assert response.json()['state'] == 'unavailable'
