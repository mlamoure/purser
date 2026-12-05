"""``GET /transactions`` with an ``offset`` past bigint's range (#940 item 1):
a 422 that names the parameter, not a server error from the database."""

from fastapi.testclient import TestClient


def test_an_offset_past_bigint_is_refused_with_422(admin_client: TestClient) -> None:
    resp = admin_client.get("/transactions", params={"offset": "99999999999999999999999"})

    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["query", "offset"]


def test_a_large_offset_inside_the_bound_answers_an_empty_page(admin_client: TestClient) -> None:
    resp = admin_client.get("/transactions", params={"offset": str(2**62)})

    assert resp.status_code == 200
    assert resp.json()["items"] == []
