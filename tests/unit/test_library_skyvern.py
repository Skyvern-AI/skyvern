from skyvern.schemas.proxy_location import (
    GeoTarget,
    proxy_location_to_request,
)


def test_proxy_location_to_request_dumps_geotarget_values() -> None:
    assert proxy_location_to_request(GeoTarget(country="us")) == {
        "country": "US",
        "subdivision": None,
        "city": None,
        "isISP": False,
    }


def test_geotarget_schema_keeps_public_description() -> None:
    assert GeoTarget.model_json_schema()["description"]
