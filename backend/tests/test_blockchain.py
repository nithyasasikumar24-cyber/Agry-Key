"""Unit tests for Blockchain Anti-Fraud, Merkle Hashing, and Produce Registries."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
from threading import Barrier
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from app.main import app
from app.core.database import SessionLocal
from app.models.blockchain import (
    BlockchainLedgerBlock,
    OfficialFertilizerMRP,
    PlatformVerifiedSaleClaim,
    VerifiedProduceStock,
)
from app.models.marketplace import Product
from app.models.order import Order, OrderStatus
from app.models.payment import Payment, PaymentStatus
from app.models.user import User, FarmerProfile, UserRole
from app.routers.auth import get_current_user
from app.services.blockchain_service import BlockchainService

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_blockchain_db():
    db = SessionLocal()
    # Ensure sample official fertilizer MRP is present
    test_batch = "IFFCO-TEST-2026-01"
    existing = db.query(OfficialFertilizerMRP).filter(OfficialFertilizerMRP.batch_number == test_batch).first()
    if not existing:
        payload = {
            "batch_number": test_batch,
            "fertilizer_name": "IFFCO Nano Urea 500ml",
            "manufacturer": "IFFCO India Ltd",
            "official_mrp_inr": 225.0,
        }
        h = BlockchainService.calculate_merkle_hash(payload)
        rec = OfficialFertilizerMRP(
            batch_number=test_batch,
            manufacturer="IFFCO India Ltd",
            fertilizer_name="IFFCO Nano Urea 500ml",
            official_mrp_inr=225.0,
            merkle_hash=h,
            qr_code_payload=f'{{"batch":"{test_batch}","mrp":225.0,"hash":"{h}"}}',
        )
        db.add(rec)
        db.commit()

    # Ensure farmer user exists
    farmer = db.query(User).filter(User.phone_number == "+919988776655").first()
    if not farmer:
        farmer = User(
            phone_number="+919988776655",
            full_name="Palakkad Verified Farmer",
            role=UserRole.FARMER,
        )
        db.add(farmer)
        db.commit()
        db.refresh(farmer)

        profile = FarmerProfile(
            user_id=farmer.id,
            state="Kerala",
            district="Palakkad",
        )
        db.add(profile)
        db.commit()

    db.close()
    yield


def _create_sale_entities(
    payment_status=PaymentStatus.SUCCESS,
    unrelated_order=False,
    payment_amount=Decimal("100.00"),
):
    db = SessionLocal()
    token = uuid.uuid4().hex[:12]
    farmer = db.query(User).filter(User.phone_number == "+919988776655").first()
    profile = db.query(FarmerProfile).filter(FarmerProfile.user_id == farmer.id).first()
    buyer = User(
        phone_number=f"+9197{token[:10]}",
        full_name="Sale Test Buyer",
        role=UserRole.BUYER,
    )
    db.add(buyer)
    db.commit()
    db.refresh(buyer)

    stock = BlockchainService.register_produce(
        db=db,
        farmer_profile_id=profile.id,
        produce_type=f"Sale Test Produce {token}",
        quantity=20.0,
    )

    order_farmer_id = farmer.id
    if unrelated_order:
        other_farmer = User(
            phone_number=f"+9196{token[:10]}",
            full_name="Unrelated Sale Farmer",
            role=UserRole.FARMER,
        )
        db.add(other_farmer)
        db.commit()
        db.refresh(other_farmer)
        other_profile = FarmerProfile(
            user_id=other_farmer.id,
            state="Kerala",
            district="Kozhikode",
        )
        db.add(other_profile)
        db.commit()
        order_farmer_id = other_farmer.id

    product = Product(
        farmer_id=order_farmer_id,
        name=f"Sale Test Product {token}",
        crop_type="Test Produce",
        district="Palakkad",
        quantity=20.0,
        unit="kg",
        price_per_unit=10.0,
        is_active=True,
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    order = Order(
        buyer_id=buyer.id,
        farmer_id=order_farmer_id,
        product_id=product.id,
        product_name=product.name,
        quantity=10.0,
        unit="kg",
        price_per_unit=Decimal("10.00"),
        total_amount=Decimal("100.00"),
        delivery_address="Test Sale Address",
        status=OrderStatus.CONFIRMED,
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    if payment_status is not None:
        payment = Payment(
            order_id=order.id,
            buyer_id=buyer.id,
            razorpay_order_id=f"order_sale_test_{token}",
            razorpay_payment_id=(
                f"pay_sale_test_{token}"
                if payment_status == PaymentStatus.SUCCESS
                else None
            ),
            razorpay_signature=(
                f"sig_sale_test_{token}"
                if payment_status == PaymentStatus.SUCCESS
                else None
            ),
            amount=payment_amount,
            currency="INR",
            status=payment_status,
        )
        db.add(payment)
        db.commit()
        db.refresh(payment)
        payment_id = payment.id
    else:
        payment_id = None

    result = {
        "farmer_id": farmer.id,
        "batch_id": stock.produce_batch_id,
        "order_id": order.id,
        "payment_id": payment_id,
    }
    db.close()
    return result


def _get_farmer(user_id):
    db = SessionLocal()
    try:
        return db.query(User).filter(User.id == user_id).first()
    finally:
        db.close()


def _record_sale_as_farmer(entities, sale_overrides=None):
    payload = {
        "produce_batch_id": entities["batch_id"],
        "quantity_sold": 10.0,
        "sale_price_total": 100.0,
        "order_id": entities["order_id"],
        "verification_tier": "PLATFORM_VERIFIED",
    }
    if sale_overrides:
        payload.update(sale_overrides)
    app.dependency_overrides[get_current_user] = lambda: _get_farmer(entities["farmer_id"])
    try:
        return client.post("/api/v1/blockchain/record-sale", json=payload)
    finally:
        app.dependency_overrides.clear()


def test_merkle_hash_calculation():
    payload_a = {"item": "Paddy", "quantity": 100}
    payload_b = {"quantity": 100, "item": "Paddy"}
    # Canonical ordering produces identical hash
    assert BlockchainService.calculate_merkle_hash(payload_a) == BlockchainService.calculate_merkle_hash(payload_b)


def test_verify_fertilizer_authentic_and_overcharging():
    # 1. Authentic at normal price
    resp = client.post(
        "/api/v1/blockchain/verify-fertilizer",
        json={"batch_number": "IFFCO-TEST-2026-01", "dealer_asking_price": 225.0},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["is_authentic"] is True
    assert data["status"] == "AUTHENTIC"
    assert data["official_mrp_inr"] == 225.0
    assert data["overcharging_detected"] is False

    # 2. Overcharging dealer asking 275 INR
    resp_overcharge = client.post(
        "/api/v1/blockchain/verify-fertilizer",
        json={"batch_number": "IFFCO-TEST-2026-01", "dealer_asking_price": 275.0},
    )
    assert resp_overcharge.status_code == 200
    data_oc = resp_overcharge.json()
    assert data_oc["overcharging_detected"] is True
    assert data_oc["overcharge_amount_inr"] == 50.0

    # 3. GET endpoint for QR barcode scanner links
    resp_get = client.get("/api/v1/blockchain/verify-fertilizer?batch_number=IFFCO-TEST-2026-01")
    assert resp_get.status_code == 200
    assert resp_get.json()["is_authentic"] is True


def test_verify_fertilizer_unregistered_counterfeit():
    resp = client.post(
        "/api/v1/blockchain/verify-fertilizer",
        json={"batch_number": "FAKE-DEALER-BATCH-999"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["is_authentic"] is False
    assert data["status"] == "UNREGISTERED_BATCH"


def test_register_and_verify_produce_stock():
    db = SessionLocal()
    farmer = db.query(User).filter(User.phone_number == "+919988776655").first()
    db.close()

    app.dependency_overrides[get_current_user] = lambda: farmer

    # Register produce
    resp = client.post(
        "/api/v1/blockchain/register-produce",
        json={"produce_type": "Palakkad Matta Rice", "quantity": 500.0, "quantity_unit": "kg"},
    )
    app.dependency_overrides.clear()
    assert resp.status_code == 201
    prod_data = resp.json()
    assert prod_data["produce_batch_id"].startswith("PROD-")
    assert prod_data["quantity"] == 500.0
    batch_id = prod_data["produce_batch_id"]

    # Verify produce provenance via POST
    verify_resp = client.post(
        "/api/v1/blockchain/verify-produce",
        json={"identifier": batch_id},
    )
    assert verify_resp.status_code == 200
    v_data = verify_resp.json()
    assert v_data["is_verified"] is True
    assert v_data["produce_type"] == "Palakkad Matta Rice"
    assert v_data["anti_hoarding_verified"] is True

    # Record sale under PLATFORM_VERIFIED tier
    app.dependency_overrides[get_current_user] = lambda: farmer
    sale_resp = client.post(
        "/api/v1/blockchain/record-sale",
        json={
            "produce_batch_id": batch_id,
            "quantity_sold": 150.0,
            "sale_price_total": 7500.0,
            "verification_tier": "PLATFORM_VERIFIED",
            "buyer_details": "Agry-Key Verified Co-Op",
        },
    )
    app.dependency_overrides.clear()
    assert sale_resp.status_code == 200
    s_data = sale_resp.json()
    assert s_data["status"] == "SUCCESS"
    assert s_data["verification_tier"] == "SELF_REPORTED"
    assert s_data["remaining_verified_stock"] == 350.0


def test_blockchain_ledger_blocks_retrieval():
    resp = client.get("/api/v1/blockchain/ledger?limit=10")
    assert resp.status_code == 200
    blocks = resp.json()
    assert isinstance(blocks, list)
    if len(blocks) > 0:
        assert "block_hash" in blocks[0]
        assert "previous_hash" in blocks[0]


def test_produce_registration_and_sale_ownership_enforcement():
    """Validates that a farmer cannot register produce or record a sale against another farmer's profile/batch."""
    db = SessionLocal()
    farmer_a = db.query(User).filter(User.phone_number == "+919988776655").first()
    farmer_b = db.query(User).filter(User.phone_number == "+919988776600").first()
    if not farmer_b:
        farmer_b = User(
            phone_number="+919988776600",
            full_name="Second Kerala Farmer",
            role=UserRole.FARMER,
        )
        db.add(farmer_b)
        db.commit()
        db.refresh(farmer_b)
        profile_b = FarmerProfile(user_id=farmer_b.id, state="Kerala", district="Wayanad")
        db.add(profile_b)
        db.commit()

    farmer_a_id = farmer_a.id
    farmer_a_profile_id = farmer_a.profile.id
    farmer_b_id = farmer_b.id
    db.close()

    def _get_farmer_a():
        s = SessionLocal()
        return s.query(User).filter(User.id == farmer_a_id).first()

    def _get_farmer_b():
        s = SessionLocal()
        return s.query(User).filter(User.id == farmer_b_id).first()

    # 1. Farmer A registers produce batch
    app.dependency_overrides[get_current_user] = _get_farmer_a
    resp = client.post(
        "/api/v1/blockchain/register-produce",
        json={"produce_type": "Wayanad Robusta Coffee", "quantity": 300.0, "quantity_unit": "kg"},
    )
    assert resp.status_code == 201
    batch_id = resp.json()["produce_batch_id"]
    app.dependency_overrides.clear()

    # 2. Farmer B attempts to record a sale on Farmer A's batch -> 403 Forbidden
    app.dependency_overrides[get_current_user] = _get_farmer_b
    unauth_sale = client.post(
        "/api/v1/blockchain/record-sale",
        json={
            "produce_batch_id": batch_id,
            "quantity_sold": 50.0,
            "sale_price_total": 2500.0,
            "verification_tier": "PLATFORM_VERIFIED",
        },
    )
    assert unauth_sale.status_code == 403
    assert "belonging to your own farmer profile" in unauth_sale.json()["detail"].lower()

    # 3. Farmer B attempts to register produce using Farmer A's profile id -> 403 Forbidden
    unauth_reg = client.post(
        "/api/v1/blockchain/register-produce",
        json={
            "farmer_profile_id": farmer_a_profile_id,
            "produce_type": "Sneaky Wayanad Coffee",
            "quantity": 100.0,
            "quantity_unit": "kg",
        },
    )
    assert unauth_reg.status_code == 403
    assert "under your own farmer profile" in unauth_reg.json()["detail"].lower()
    app.dependency_overrides.clear()


def test_missing_produce_batch_cannot_be_recorded_as_a_sale():
    db = SessionLocal()
    farmer = db.query(User).filter(User.phone_number == "+919988776655").first()
    farmer_id = farmer.id
    db.close()

    app.dependency_overrides[get_current_user] = lambda: _get_farmer(farmer_id)
    try:
        response = client.post(
            "/api/v1/blockchain/record-sale",
            json={
                "produce_batch_id": "PROD-MISSING-TEST",
                "quantity_sold": 1.0,
                "sale_price_total": 10.0,
                "verification_tier": "PLATFORM_VERIFIED",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404


@pytest.mark.parametrize(
    "payment_status",
    [None, PaymentStatus.PENDING, PaymentStatus.FAILED],
    ids=["missing-payment", "pending-payment", "failed-payment"],
)
def test_unsettled_payment_cannot_produce_platform_verified_sale(payment_status):
    entities = _create_sale_entities(payment_status=payment_status)
    db = SessionLocal()
    ledger_count = db.query(BlockchainLedgerBlock).count()
    db.close()

    response = _record_sale_as_farmer(entities)

    db = SessionLocal()
    try:
        assert response.status_code == 409
        assert db.query(BlockchainLedgerBlock).count() == ledger_count
        stock = (
            db.query(VerifiedProduceStock)
            .filter(VerifiedProduceStock.produce_batch_id == entities["batch_id"])
            .first()
        )
        assert stock.quantity == 20.0
    finally:
        db.close()


def test_payment_for_another_farmer_cannot_verify_sale():
    entities = _create_sale_entities(unrelated_order=True)
    response = _record_sale_as_farmer(entities)

    assert response.status_code == 403


def test_payment_for_another_order_cannot_verify_sale():
    entities = _create_sale_entities(payment_status=None)
    db = SessionLocal()
    order = db.query(Order).filter(Order.id == entities["order_id"]).first()
    unrelated_order = Order(
        buyer_id=order.buyer_id,
        farmer_id=order.farmer_id,
        product_id=order.product_id,
        product_name=order.product_name,
        quantity=order.quantity,
        unit=order.unit,
        price_per_unit=order.price_per_unit,
        total_amount=order.total_amount,
        delivery_address=order.delivery_address,
        status=OrderStatus.CONFIRMED,
    )
    db.add(unrelated_order)
    db.commit()
    db.refresh(unrelated_order)
    token = uuid.uuid4().hex[:12]
    db.add(
        Payment(
            order_id=unrelated_order.id,
            buyer_id=order.buyer_id,
            razorpay_order_id=f"order_unrelated_test_{token}",
            razorpay_payment_id=f"pay_unrelated_test_{token}",
            razorpay_signature=f"sig_unrelated_test_{token}",
            amount=Decimal("100.00"),
            currency="INR",
            status=PaymentStatus.SUCCESS,
        )
    )
    db.commit()
    db.close()

    response = _record_sale_as_farmer(entities)

    assert response.status_code == 409


def test_payment_amount_must_match_confirmed_order():
    entities = _create_sale_entities(payment_amount=Decimal("99.00"))

    response = _record_sale_as_farmer(entities)

    assert response.status_code == 409


@pytest.mark.parametrize(
    "sale_overrides",
    [
        {"quantity_sold": 9.0},
        {"sale_price_total": 99.0},
    ],
    ids=["mismatched-quantity", "mismatched-sale-price"],
)
def test_mismatched_sale_cannot_use_settled_order(sale_overrides):
    entities = _create_sale_entities()
    response = _record_sale_as_farmer(entities, sale_overrides)

    assert response.status_code == 409


def test_settled_payment_for_matching_farmer_order_verifies_sale():
    entities = _create_sale_entities()

    response = _record_sale_as_farmer(entities)

    assert response.status_code == 200
    sale = response.json()
    assert sale["verification_tier"] == "PLATFORM_VERIFIED"
    db = SessionLocal()
    try:
        block = (
            db.query(BlockchainLedgerBlock)
            .filter(BlockchainLedgerBlock.block_index == sale["ledger_block_index"])
            .first()
        )
        payload = json.loads(block.data_payload)
        assert payload["order_id"] == entities["order_id"]
        assert payload["payment_id"] == entities["payment_id"]
    finally:
        db.close()


def test_settled_order_cannot_verify_multiple_sales():
    entities = _create_sale_entities()

    first_response = _record_sale_as_farmer(entities)
    replay_response = _record_sale_as_farmer(entities)

    assert first_response.status_code == 200
    assert first_response.json()["verification_tier"] == "PLATFORM_VERIFIED"
    assert replay_response.status_code == 409

    db = SessionLocal()
    try:
        claim = db.get(PlatformVerifiedSaleClaim, entities["order_id"])
        stock = (
            db.query(VerifiedProduceStock)
            .filter(VerifiedProduceStock.produce_batch_id == entities["batch_id"])
            .first()
        )
        sale_blocks = (
            db.query(BlockchainLedgerBlock)
            .filter(
                BlockchainLedgerBlock.transaction_type
                == "PRODUCE_SALE_PLATFORM_VERIFIED"
            )
            .all()
        )
        order_blocks = [
            block
            for block in sale_blocks
            if json.loads(block.data_payload).get("order_id") == entities["order_id"]
        ]
        assert claim.payment_id == entities["payment_id"]
        assert len(order_blocks) == 1
        assert stock.quantity == 10.0
    finally:
        db.close()


def test_concurrent_requests_cannot_reuse_settled_order():
    entities = _create_sale_entities()
    barrier = Barrier(2)

    def _record_sale():
        db = SessionLocal()
        try:
            barrier.wait(timeout=10)
            BlockchainService.record_sale(
                db=db,
                produce_batch_id=entities["batch_id"],
                quantity_sold=10.0,
                sale_price_total=100.0,
                order_id=entities["order_id"],
            )
            return "PLATFORM_VERIFIED"
        except HTTPException as exc:
            return exc.status_code
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: _record_sale(), range(2)))

    assert results.count("PLATFORM_VERIFIED") == 1
    assert results.count(409) == 1
    db = SessionLocal()
    try:
        claim = db.get(PlatformVerifiedSaleClaim, entities["order_id"])
        stock = (
            db.query(VerifiedProduceStock)
            .filter(VerifiedProduceStock.produce_batch_id == entities["batch_id"])
            .first()
        )
        assert claim is not None
        assert stock.quantity == 10.0
    finally:
        db.close()


def test_client_cannot_promote_offline_sale_to_platform_verified():
    entities = _create_sale_entities(payment_status=None)

    response = _record_sale_as_farmer(entities, {"order_id": None})

    assert response.status_code == 200
    assert response.json()["verification_tier"] == "SELF_REPORTED"
    db = SessionLocal()
    try:
        block = (
            db.query(BlockchainLedgerBlock)
            .filter(
                BlockchainLedgerBlock.block_index
                == response.json()["ledger_block_index"]
            )
            .first()
        )
        payload = json.loads(block.data_payload)
        assert payload["verification_tier"] == "SELF_REPORTED"
        assert "payment_id" not in payload
        assert "order_id" not in payload
    finally:
        db.close()
