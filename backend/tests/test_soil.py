"""Unit tests for soil survey endpoints and admin upload verification."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.core.regions import district_registry
from app.models.user import User, UserRole
from app.routers.auth import get_current_user
from app.routers import soil as soil_router

client = TestClient(app)


@pytest.fixture
def admin_user_override():
    admin_user = User(id=1, phone_number="+919999999999", role=UserRole.ADMIN)
    app.dependency_overrides[get_current_user] = lambda: admin_user
    try:
        yield admin_user
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def temporary_regions_root(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    regions_root = app_dir / "core" / "regions"
    regions_root.mkdir(parents=True)
    monkeypatch.setattr(soil_router, "__file__", str(app_dir / "routers" / "soil.py"))
    return regions_root


def _upload_payload(state="Kerala", district="Wayanad"):
    return {
        "state": state,
        "district": district,
        "survey_authority": "KAU Soil Survey Team",
        "last_updated": "2026-03-25",
        "panchayaths_and_taluks": [
            {
                "taluk": "Vythiri",
                "village_panchayath": "Kalpetta",
                "predominant_soil_type": "HILL_SOIL",
                "ph_level": 5.5,
                "organic_carbon_percent": 0.85,
                "nitrogen_kg_ha": 260.0,
                "phosphorus_kg_ha": 18.0,
                "potassium_kg_ha": 190.0,
                "suitable_crops": ["Coffee", "Tea", "Pepper"],
            }
        ],
    }


def test_get_district_soil_survey_palakkad():
    response = client.get("/api/v1/soil/survey/palakkad")
    assert response.status_code == 200
    data = response.json()
    assert data["district"] == "Palakkad"
    assert data["state"] == "Kerala"
    assert len(data["panchayaths_and_taluks"]) >= 4
    taluk_names = [t["taluk"] for t in data["panchayaths_and_taluks"]]
    assert "Alathur" in taluk_names
    assert "Chittur" in taluk_names


def test_get_district_soil_survey_coimbatore():
    response = client.get("/api/v1/soil/survey/coimbatore")
    assert response.status_code == 200
    data = response.json()
    assert data["district"] == "Coimbatore"
    assert data["state"] == "Tamil Nadu"
    assert len(data["panchayaths_and_taluks"]) >= 3


def test_get_district_soil_survey_not_found():
    response = client.get("/api/v1/soil/survey/nonexistent_place")
    assert response.status_code == 404


def test_upload_soil_survey_forbidden_for_non_admin():
    farmer_user = User(id=99, phone_number="+919876543210", role=UserRole.FARMER)
    app.dependency_overrides[get_current_user] = lambda: farmer_user

    try:
        response = client.post(
            "/api/v1/soil/survey-upload",
            json=_upload_payload(district="Palakkad"),
        )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("state", "district", "state_slug", "district_slug"),
    [
        ("Kerala", "Wayanad", "kerala", "wayanad"),
        ("Tamil Nadu", "New District", "tamil_nadu", "new_district"),
    ],
)
def test_upload_soil_survey_success_for_admin(
    admin_user_override,
    temporary_regions_root,
    state,
    district,
    state_slug,
    district_slug,
):
    cache_key = district_slug
    previous_survey = district_registry._soil_surveys.get(cache_key)
    district_dir = temporary_regions_root / state_slug / district_slug
    district_dir.mkdir(parents=True)
    survey_file = district_dir / "soil_survey.json"
    survey_file.write_text('{"previous": true}', encoding="utf-8")
    payload = _upload_payload(state, district)
    expected_survey = soil_router.SoilSurveyUploadRequest.model_validate(payload).model_dump()

    try:
        response = client.post("/api/v1/soil/survey-upload", json=payload)
        assert response.status_code == 200
        assert response.json()["status"] == "success"
        assert json.loads(survey_file.read_text(encoding="utf-8")) == expected_survey

        survey_res = client.get(f"/api/v1/soil/survey/{district_slug}")
        assert survey_res.status_code == 200
        assert survey_res.json()["district"] == district
    finally:
        if previous_survey is None:
            district_registry._soil_surveys.pop(cache_key, None)
        else:
            district_registry._soil_surveys[cache_key] = previous_survey


@pytest.mark.parametrize(
    ("field", "value", "expected_status"),
    [
        ("state", "../outside", 400),
        ("district", "..%2foutside", 400),
        ("state", "%2e%2e%2foutside", 400),
        ("district", "..%5coutside", 400),
        ("state", "/tmp/outside", 400),
        ("district", r"C:\outside", 400),
        ("state", r"\\server\share", 400),
        ("district", "nested/district", 400),
        ("state", r"nested\state", 400),
        ("district", " ", 400),
        ("state", "bad..slug", 400),
        ("district", "bad__slug", 400),
        ("state", "", 422),
        ("district", "", 422),
    ],
)
def test_upload_rejects_invalid_region_identifiers_before_filesystem_changes(
    admin_user_override,
    temporary_regions_root,
    field,
    value,
    expected_status,
):
    payload = _upload_payload()
    payload[field] = value

    response = client.post("/api/v1/soil/survey-upload", json=payload)

    assert response.status_code == expected_status
    assert list(temporary_regions_root.iterdir()) == []
    assert str(temporary_regions_root) not in response.text


def test_upload_rejects_state_symlink_escape(
    admin_user_override,
    temporary_regions_root,
    tmp_path,
):
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    try:
        (temporary_regions_root / "kerala").symlink_to(
            outside_dir,
            target_is_directory=True,
        )
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"Directory symlinks are unavailable: {error}")

    response = client.post(
        "/api/v1/soil/survey-upload",
        json=_upload_payload(),
    )

    assert response.status_code == 400
    assert not (outside_dir / "wayanad" / "soil_survey.json").exists()
    assert str(outside_dir) not in response.text


def test_upload_rejects_out_of_root_survey_file_symlink_overwrite(
    admin_user_override,
    temporary_regions_root,
    tmp_path,
):
    district_dir = temporary_regions_root / "kerala" / "wayanad"
    district_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.json"
    outside_file.write_text("unchanged", encoding="utf-8")
    try:
        (district_dir / "soil_survey.json").symlink_to(outside_file)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"File symlinks are unavailable: {error}")

    response = client.post(
        "/api/v1/soil/survey-upload",
        json=_upload_payload(),
    )

    assert response.status_code == 400
    assert outside_file.read_text(encoding="utf-8") == "unchanged"
    assert str(outside_file) not in response.text

