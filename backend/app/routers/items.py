from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import Item, ItemClaim, User, Family, ClaimStatus
from app.schemas import (
    ItemCreate,
    ItemUpdate,
    ItemResponse,
    ItemClaimCreate,
    ItemClaimUpdate,
    ItemClaimResponse,
    ScrapeLinkRequest,
    ScrapeLinkResponse,
)
from app.scraper import scrape_opengraph_metadata, sanitize_url

router = APIRouter(tags=["Wishlist Items & Claims"])


@router.post("/items/scrape-link", response_model=ScrapeLinkResponse)
async def scrape_product_link(
    payload: ScrapeLinkRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Scrapes Open Graph, Twitter Cards, Schema.org and standard metadata from a product link
    to prefill item fields (title, price, image, description, site name).
    """
    clean_url = sanitize_url(payload.url) or payload.url.strip()
    if not clean_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid URL is required",
        )
    result = await scrape_opengraph_metadata(clean_url)
    return ScrapeLinkResponse(**result)


@router.post("/items/rescan-images")
async def rescan_family_images(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Re-scrape family wishlist links to refresh missing or newly supported images.
    """
    family_items = (
        db.query(Item)
        .join(User, Item.user_id == User.id)
        .filter(
            User.family_id == current_user.family_id,
            Item.is_archived.is_(False),
        )
        .all()
    )

    rescanned = 0
    updated = 0
    for item in family_items:
        source_url = item.url or item.alt_url
        if not source_url:
            continue

        rescanned += 1
        try:
            result = await scrape_opengraph_metadata(source_url)
            image_url = result.get("image_url")
            if image_url and item.image_url != image_url:
                item.image_url = sanitize_url(image_url)
                updated += 1
        except Exception:
            continue

    if updated:
        db.commit()

    return {"rescanned": rescanned, "updated": updated}



@router.get("/users/{user_id}/items", response_model=List[ItemResponse])
def get_user_wishlist(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Fetch all wishlist items for a family member.
    Enforces privacy firewall:
    - If current_user is the OWNER (current_user.id == user_id):
      All claim info is redacted (claim=None).
    - If current_user is ANOTHER family member:
      Claim status, purchaser alias, and secret notes are included.
    """
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    # Access control: Must belong to the same family
    if target_user.family_id != current_user.family_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot view wishlists outside of your family circle",
        )

    items = (
        db.query(Item)
        .filter(Item.user_id == user_id, Item.is_archived.is_(False))
        .order_by(Item.created_at.desc())
        .all()
    )

    return [item.to_dict(viewer_user_id=current_user.id) for item in items]


@router.post("/items", response_model=ItemResponse, status_code=status.HTTP_201_CREATED)
def create_wishlist_item(
    payload: ItemCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Add a new item to the authenticated user's wishlist.
    """
    return _create_wishlist_item(payload, current_user, current_user, db)


@router.post("/users/{user_id}/items", response_model=ItemResponse, status_code=status.HTTP_201_CREATED)
def create_wishlist_item_for_member(
    user_id: int,
    payload: ItemCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Add an item to another member's wishlist within the authenticated user's family."""
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    if target_user.family_id != current_user.family_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only add gifts to wishlists in your family circle",
        )
    if target_user.id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Use your own wishlist to add a gift for yourself",
        )

    return _create_wishlist_item(payload, target_user, current_user, db)


def _create_wishlist_item(
    payload: ItemCreate,
    target_user: User,
    current_user: User,
    db: Session,
):
    item = Item(
        user_id=target_user.id,
        title=payload.title.strip(),
        description=payload.description.strip() if payload.description else None,
        url=sanitize_url(payload.url) if payload.url else None,
        alt_url=sanitize_url(payload.alt_url) if payload.alt_url else None,
        image_url=sanitize_url(payload.image_url) if payload.image_url else None,
        price=payload.price,
        priority=payload.priority,
        is_on_sale=payload.is_on_sale,
        added_on_behalf=target_user.id != current_user.id,
    )
    db.add(item)
    db.commit()
    db.refresh(item)

    return item.to_dict(viewer_user_id=current_user.id)


@router.put("/items/{item_id}", response_model=ItemResponse)
def update_wishlist_item(
    item_id: int,
    payload: ItemUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Update details of a wishlist item. Only the item owner can update it.
    """
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    if item.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only edit items on your own wishlist",
        )

    if "title" in payload.model_fields_set and payload.title is not None:
        item.title = payload.title.strip()
    if "description" in payload.model_fields_set:
        item.description = payload.description.strip() if payload.description else None
    if "url" in payload.model_fields_set:
        item.url = sanitize_url(payload.url) if payload.url else None
    if "alt_url" in payload.model_fields_set:
        item.alt_url = sanitize_url(payload.alt_url) if payload.alt_url else None
    if "image_url" in payload.model_fields_set:
        item.image_url = sanitize_url(payload.image_url) if payload.image_url else None
    if "price" in payload.model_fields_set and payload.price is not None:
        item.price = payload.price
    if "priority" in payload.model_fields_set and payload.priority is not None:
        item.priority = payload.priority
    if "is_on_sale" in payload.model_fields_set and payload.is_on_sale is not None:
        item.is_on_sale = payload.is_on_sale
    if "is_archived" in payload.model_fields_set and payload.is_archived is not None:
        item.is_archived = payload.is_archived

    db.commit()
    db.refresh(item)

    return item.to_dict(viewer_user_id=current_user.id)


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_wishlist_item(
    item_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Delete a wishlist item. Only the owner (or family admin) can delete it.
    If item deletion is disabled in the family settings, nobody can delete items.
    """
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    if item.owner.family_id != current_user.family_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot delete items outside of your family circle",
        )

    is_owner = item.user_id == current_user.id
    if not is_owner and not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete your own items",
        )

    # Check if item deletion is enabled in family settings
    family = db.query(Family).filter(Family.id == current_user.family_id).first()
    if family and not family.allow_item_deletion and not (is_owner and item.added_on_behalf):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Item deletion has been disabled for this family.",
        )

    db.delete(item)
    db.commit()
    return None


# ==========================================
# Claiming & Purchasing Routes
# ==========================================
@router.post("/items/{item_id}/claim", response_model=ItemClaimResponse, status_code=status.HTTP_201_CREATED)
def claim_item(
    item_id: int,
    payload: ItemClaimCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Claim or mark purchased an item on another family member's wishlist.
    - Owner CANNOT claim their own item.
    - Prevents double-claiming if already claimed.
    """
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    # Item owner check
    if item.user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot claim an item on your own wishlist!",
        )

    # Family scope check
    if item.owner.family_id != current_user.family_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot claim items from a different family circle",
        )

    # Check if already claimed
    if item.claim:
        claimer_name = item.claim.claimed_by.alias if item.claim.claimed_by else "another member"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This gift has already been claimed or purchased by {claimer_name}.",
        )

    claim = ItemClaim(
        item_id=item.id,
        user_id=current_user.id,
        status=payload.status,
        notes=payload.notes.strip() if payload.notes else None,
    )
    db.add(claim)
    db.commit()
    db.refresh(claim)

    return claim.to_dict(viewer_user_id=current_user.id)


@router.patch("/items/{item_id}/claim", response_model=ItemClaimResponse)
def update_item_claim(
    item_id: int,
    payload: ItemClaimUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Update status or secret note on an item claimed by the current user.
    """
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    claim = item.claim
    if not claim:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This item is not claimed yet",
        )

    if claim.user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only modify claims you created",
        )

    if payload.status is not None:
        claim.status = payload.status
    if payload.notes is not None:
        claim.notes = payload.notes.strip() if payload.notes else None

    db.commit()
    db.refresh(claim)

    return claim.to_dict(viewer_user_id=current_user.id)


@router.delete("/items/{item_id}/claim", status_code=status.HTTP_204_NO_CONTENT)
def unclaim_item(
    item_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Release a claim on an item. Only the user who claimed it (or admin) can unclaim.
    """
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    claim = item.claim
    if not claim:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Item is not claimed",
        )

    if claim.user_id != current_user.id and not current_user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only release your own claim",
        )

    db.delete(claim)
    db.commit()
    return None
