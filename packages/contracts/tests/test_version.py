from videx_contracts import API_PREFIX, API_VERSION


def test_route_prefix_matches_api_version() -> None:
    assert API_VERSION == "1"
    assert API_PREFIX == "/api/v1"
