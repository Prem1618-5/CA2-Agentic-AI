import pytest

from mine_agent.tools import geospatial as geo


def test_haversine_one_degree_latitude():
    assert geo.haversine_m(0, 0, 1, 0) == pytest.approx(111_195, rel=1e-3)


def test_point_in_polygon():
    sq = [(0, 0), (0, 1), (1, 1), (1, 0)]
    assert geo.point_in_polygon(0.5, 0.5, sq)
    assert not geo.point_in_polygon(1.5, 0.5, sq)


def test_dbscan_clusters_and_noise():
    pts = [geo.GeoPoint(id=f"a{i}", lat=23.745 + i * 0.001, lon=86.41, value=1) for i in range(3)]
    pts.append(geo.GeoPoint(id="far", lat=23.80, lon=86.50, value=1))
    out = geo.cluster_points(geo.ClusterInput(points=pts, eps_m=200, min_points=2))
    assert len(out["clusters"]) == 1
    assert sorted(out["clusters"][0]["ids"]) == ["a0", "a1", "a2"]
    assert out["noise"] == ["far"]


def test_idw_hotspot_near_highest_value():
    pts = [geo.GeoPoint(id="lo", lat=0.0, lon=0.0, value=0), geo.GeoPoint(id="hi", lat=0.01, lon=0.01, value=10)]
    out = geo.idw_surface(geo.IdwInput(points=pts, min_lat=0, max_lat=0.01, min_lon=0, max_lon=0.01, cells=10))
    hs = out["hotspot"]
    assert hs["lat"] > 0.008 and hs["lon"] > 0.008


def test_assets_within_sorted_and_population():
    assets = [{"name": "near", "lat": 0.001, "lon": 0, "population": 10},
              {"name": "mid", "lat": 0.003, "lon": 0, "population": 5},
              {"name": "far", "lat": 0.1, "lon": 0, "population": 99}]
    out = geo.assets_within(geo.AssetsWithinInput(lat=0, lon=0, radius_m=500, assets=assets))
    assert [a["name"] for a in out["assets"]] == ["near", "mid"]
    assert out["population_exposed"] == 15


def test_geo_validation_rejects_bad_coordinates():
    with pytest.raises(ValueError):
        geo.GeoPoint(id="x", lat=95, lon=0)
