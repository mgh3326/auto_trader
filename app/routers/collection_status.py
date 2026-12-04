"""Machine-token collection inventory status."""

from datetime import UTC, datetime

from fastapi import APIRouter

from app.services.collection_status import collection_status

router = APIRouter(prefix="/trading", tags=["collection-status"])


@router.get("/api/collection-status")
async def get_collection_status() -> dict:
    return await collection_status(datetime.now(UTC))
