"""
Frontend-compat settings endpoints (/api/settings/...).

  Workspace:      GET/PUT/DELETE /api/settings/workspace
  Notifications:  GET/PUT        /api/settings/notifications   (PUT takes a partial patch)
  Billing:        GET            /api/settings/billing
                  POST           /api/settings/billing/checkout        (returns Stripe SetupIntent clientSecret)
                  POST           /api/settings/billing/cancel
                  PUT            /api/settings/billing/plan             (existing subscription only — no card)
                  POST           /api/settings/billing/payment-method/setup-intent
  API keys:       GET/POST       /api/settings/api-keys
                  DELETE         /api/settings/api-keys/{id}
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.core import pq_crypto, subscription_guard
from app.core.rate_limit import limiter
from app.core.rbac import require_admin, require_owner, resolve_role
from sqlalchemy import func, select, update as _sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.frontend import helpers
from app.config import settings
from app.core.security import hash_password
from app.database import get_db
from app.models.subscription import SubscriptionStatus
from app.models.tenant import Tenant
from app.models.conversation import Conversation
from app.models.invite import Invite
from app.models.tenant_settings import ApiKey, NotificationSetting, PaymentMethod
from app.models.tenant_user import TenantRole, TenantUser
from app.models.user import User
from app.services import team_service
from app.services.auth_service import invalidate_user_cache, revoke_all_refresh_tokens
from app.schemas.frontend import (
    FEApiKey,
    FEBillingInfo,
    FECheckoutRequest,
    FEConfirmSetupRequest,
    FEConfirmTopupRequest,
    FEWalletTopupIntentResponse,
    FESubscriptionStatus,
    FECheckoutResponse,
    FEChangePlanRequest,
    FECreateApiKeyRequest,
    FECreateApiKeyResponse,
    FEInviteRequest,
    FEChangeRoleRequest,
    FESecuritySettings,
    FEUpdateSecurityRequest,
    FEMember,
    FEPendingInvite,
    FETeamRoster,
    FENotificationSettings,
    FENotificationSettingsPatch,
    FEPaymentMethod,
    FESaveWorkspaceSettingsResponse,
    FESetupIntentResponse,
    FESuccessResponse,
    FEWalletTopupRequest,
    FEWalletTopupResponse,
    FEWalletTransaction,
    FEWalletTransactionsResponse,
    FEWorkspaceSettings,
)
from app.services import stripe_service
from app.services.auth_service import _slugify, get_current_user

router = APIRouter(prefix="/settings", tags=["Frontend — Settings"])

# ── Workspace ─────────────────────────────────────────────────────────────────

def _fe_workspace(tenant: Tenant) -> FEWorkspaceSettings:
    return FEWorkspaceSettings(
        name=tenant.workspace_name if tenant.workspace_name != "__pending__" else "",
        urlSlug=tenant.slug,
        industry=tenant.business_category or "",
    )

@router.get("/workspace", response_model=FEWorkspaceSettings)
async def get_workspace(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FEWorkspaceSettings:
    tenant = await helpers.get_tenant(current_user, db)
    return _fe_workspace(tenant)

@router.put("/workspace", response_model=FESaveWorkspaceSettingsResponse)
async def save_workspace(
    body: FEWorkspaceSettings,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> FESaveWorkspaceSettingsResponse:
    tenant = await helpers.get_tenant(current_user, db)

    if not body.name.strip():
        # Previously a blank name was silently ignored but still answered
        # 200, which the UI rendered as a successful save.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Workspace name cannot be empty.")
    tenant.workspace_name = body.name.strip()
    if body.industry.strip():
        tenant.business_category = body.industry.strip()

    new_slug = _slugify(body.urlSlug.strip()) if body.urlSlug.strip() else tenant.slug
    if new_slug != tenant.slug:
        result = await db.execute(
            select(Tenant).where(Tenant.slug == new_slug, Tenant.id != tenant.id)
        )
        if result.scalar_one_or_none() is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This workspace URL is already taken.",
            )
        tenant.slug = new_slug

    await db.flush()
    return FESaveWorkspaceSettingsResponse(success=True, settings=_fe_workspace(tenant))

@router.delete("/workspace", response_model=FESuccessResponse)
async def delete_workspace(
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FESuccessResponse:
    """Soft-delete: deactivates the tenant and the user so every later request is rejected."""
    tenant = await helpers.get_tenant(current_user, db)
    tenant.is_active = False
    current_user.is_active = False
    await db.flush()
    invalidate_user_cache(current_user.id)
    return FESuccessResponse()

# ── Notifications ─────────────────────────────────────────────────────────────

async def _get_or_create_notifications(user: User, db: AsyncSession) -> NotificationSetting:
    result = await db.execute(
        select(NotificationSetting).where(NotificationSetting.tenant_id == user.tenant_id)
    )
    record = result.scalar_one_or_none()
    if record is None:
        record = NotificationSetting(tenant_id=user.tenant_id)
        db.add(record)
        await db.flush()
    return record

def _fe_notifications(record: NotificationSetting) -> FENotificationSettings:
    return FENotificationSettings(
        unresolvedConversations=record.unresolved_conversations,
        weeklySummary=record.weekly_summary,
        knowledgeGapsDetected=record.knowledge_gaps_detected,
        planUsageWarnings=record.plan_usage_warnings,
        productUpdates=record.product_updates,
    )

@router.get("/notifications", response_model=FENotificationSettings)
async def get_notifications(
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> FENotificationSettings:
    record = await _get_or_create_notifications(current_user, db)
    return _fe_notifications(record)

@router.put("/notifications", response_model=FENotificationSettings)
async def update_notifications(
    body: FENotificationSettingsPatch,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> FENotificationSettings:
    record = await _get_or_create_notifications(current_user, db)
    if body.unresolvedConversations is not None:
        record.unresolved_conversations = body.unresolvedConversations
    if body.weeklySummary is not None:
        record.weekly_summary = body.weeklySummary
    if body.knowledgeGapsDetected is not None:
        record.knowledge_gaps_detected = body.knowledgeGapsDetected
    if body.planUsageWarnings is not None:
        record.plan_usage_warnings = body.planUsageWarnings
    if body.productUpdates is not None:
        record.product_updates = body.productUpdates
    await db.flush()
    return _fe_notifications(record)

# ── Billing ───────────────────────────────────────────────────────────────────

_FE_STATUS: dict[SubscriptionStatus, str] = {
    SubscriptionStatus.active: "Active",
    SubscriptionStatus.trial: "Trialing",
    SubscriptionStatus.cancelled: "Canceled",
    SubscriptionStatus.expired: "Canceled",
}

async def _get_or_create_payment_method(user: User, db: AsyncSession) -> PaymentMethod:
    result = await db.execute(
        select(PaymentMethod).where(PaymentMethod.tenant_id == user.tenant_id)
    )
    record = result.scalar_one_or_none()
    if record is None:
        record = PaymentMethod(tenant_id=user.tenant_id)
        db.add(record)
        await db.flush()
    return record

async def _billing_info(user: User, db: AsyncSession) -> FEBillingInfo:
    subscription = await helpers.get_subscription(user.tenant_id, db)
    if subscription is not None:
        # Stripe is the source of truth: reconcile first so the page never
        # shows a stale plan/status/card when a webhook was missed or delayed.
        await stripe_service.refresh_from_stripe(subscription, db)
        await stripe_service.ensure_card_synced(subscription, db)
    payment = await _get_or_create_payment_method(user, db)
    fe_plan = helpers.fe_plan_for_subscription(subscription)

    fe_status = _FE_STATUS.get(subscription.status, "Active") if subscription else "Active"

    renews_on = helpers.first_of_next_month()
    if subscription is not None and subscription.expires_at is not None:
        renews_on = subscription.expires_at
    # "Past Due" = a renewal charge failed and access is paused.
    if subscription is not None and subscription.status == SubscriptionStatus.expired and subscription.stripe_subscription_id:
        fe_status = "Past Due"

    trial_ends_on = None
    if subscription is not None and subscription.status == SubscriptionStatus.trial and subscription.expires_at:
        trial_ends_on = helpers.format_date(subscription.expires_at)

    # Prepaid wallet + signup trial — separate concept from the plan
    # subscription above. See app/services/wallet_service.py. Once a real
    # paid plan is active, the signup trial banner is moot even if
    # trial_ended_at was never flipped (that field only flips lazily, on
    # actual usage past the limit) — showing "Free trial: N days left"
    # next to an Active paid plan reads as a contradictory, broken state.
    tenant = await helpers.get_tenant(user, db)
    trial_messages_remaining = None
    trial_days_remaining = None
    has_active_paid_plan = subscription is not None and subscription.status == SubscriptionStatus.active
    if tenant.trial_ended_at is None and not has_active_paid_plan:
        trial_messages_remaining = max(0, settings.TRIAL_MESSAGE_LIMIT - (tenant.trial_messages_used or 0))
        days_elapsed = (helpers._utcnow() - helpers._as_aware(tenant.created_at)).days
        trial_days_remaining = max(0, settings.TRIAL_DURATION_DAYS - days_elapsed)

    from app.core.subscription_guard import _currently_usable

    access_active = subscription is not None and _currently_usable(subscription)
    return FEBillingInfo(
        planId=fe_plan,
        status=fe_status,
        priceLabel=helpers.PLAN_PRICE_LABELS[fe_plan],
        renewsOn=helpers.format_date(renews_on),
        # The row is seeded with placeholder defaults ("VISA"/"0000"/"12/30")
        # until the Stripe webhook syncs a real card; don't present those as
        # a card on file.
        paymentMethod=(
            FEPaymentMethod(brand=payment.brand, last4=payment.last4, expiry=payment.expiry)
            if payment.last4 and payment.last4 != "0000"
            else None
        ),
        trialEndsOn=trial_ends_on,
        accessActive=access_active,
        cancelAtPeriodEnd=bool(access_active and subscription.status == SubscriptionStatus.cancelled),
        walletBalanceUsd=float(tenant.balance_usd or 0),
        trialMessagesRemaining=trial_messages_remaining,
        trialDaysRemaining=trial_days_remaining,
    )

@router.get("/billing", response_model=FEBillingInfo)
async def get_billing(
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEBillingInfo:
    return await _billing_info(current_user, db)

@router.post("/billing/checkout", response_model=FECheckoutResponse)
@limiter.limit("10/minute")
async def start_checkout(
    request: Request,
    body: FECheckoutRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FECheckoutResponse:
    """Starts (or restarts) a 3-day trial on the chosen plan and returns a
    SetupIntent client secret for the frontend to collect the card via
    Stripe Elements. The local Subscription row is only updated with the
    Stripe IDs here — plan/status/quota land once the webhook confirms the
    trial actually started."""
    tenant = await helpers.get_tenant(current_user, db)
    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No subscription found.")

    plan_name = helpers.FE_TO_BE_PLAN[body.planId]
    try:
        client_secret = await stripe_service.start_trial_subscription(
            tenant, current_user, subscription, plan_name, db, skip_trial=body.skipTrial
        )
    except stripe_service.BillingError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return FECheckoutResponse(clientSecret=client_secret)

@router.post("/billing/cancel", response_model=FEBillingInfo)
async def cancel_plan(
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEBillingInfo:
    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No subscription found.")
    await stripe_service.cancel_subscription(subscription, db)
    return await _billing_info(current_user, db)

@router.put("/billing/plan", response_model=FEBillingInfo)
async def change_plan(
    body: FEChangePlanRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEBillingInfo:
    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No subscription found.")
    if not subscription.stripe_subscription_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active subscription to change — start checkout first.",
        )

    plan_name = helpers.FE_TO_BE_PLAN[body.planId]
    try:
        await stripe_service.change_subscription_plan(subscription, plan_name, db)
    except stripe_service.BillingError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return await _billing_info(current_user, db)

@router.post("/billing/start-plan", response_model=FEBillingInfo)
@limiter.limit("10/minute")
async def start_plan_now(
    request: Request,
    body: FEChangePlanRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEBillingInfo:
    """Ends the free trial now and starts the chosen plan (charged immediately)."""
    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    if subscription is None or not subscription.stripe_subscription_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No subscription to start — begin checkout first.")
    try:
        await stripe_service.start_plan_now(subscription, helpers.FE_TO_BE_PLAN[body.planId], db)
    except stripe_service.BillingError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return await _billing_info(current_user, db)

@router.post("/billing/payment-method/setup-intent", response_model=FESetupIntentResponse)
async def create_payment_method_setup_intent(
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FESetupIntentResponse:
    """Returns a SetupIntent client secret for updating the card on file.
    The actual brand/last4/expiry update happens via the
    setup_intent.succeeded webhook once Stripe confirms the new card."""
    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No subscription found.")
    try:
        client_secret = await stripe_service.create_card_update_setup_intent(subscription)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    return FESetupIntentResponse(clientSecret=client_secret)

@router.post("/billing/payment-method/confirm", response_model=FEBillingInfo)
async def confirm_payment_method(
    body: FEConfirmSetupRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEBillingInfo:
    """Called right after Stripe confirms a new card: makes it the default for
    the customer and the subscription (see stripe_service.confirm_card_setup)."""
    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    if subscription is None or not subscription.stripe_customer_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No subscription found.")
    try:
        await stripe_service.confirm_card_setup(subscription, body.setupIntentId, db)
    except stripe_service.BillingError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return await _billing_info(current_user, db)

@router.post("/billing/wallet/topup-intent", response_model=FEWalletTopupIntentResponse)
@limiter.limit("10/minute")
async def start_wallet_topup_intent(
    request: Request,
    body: FEWalletTopupRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEWalletTopupIntentResponse:
    """In-app wallet top-up: returns a PaymentIntent client secret for the
    dashboard's 'Add funds' dialog (Stripe Elements, button says 'Pay $X')."""
    tenant = await helpers.get_tenant(current_user, db)
    try:
        result = await stripe_service.create_wallet_topup_intent(tenant, current_user, body.amountUsd, db)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return FEWalletTopupIntentResponse(**result)

@router.post("/billing/wallet/topup/confirm", response_model=FEBillingInfo)
async def confirm_wallet_topup(
    body: FEConfirmTopupRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEBillingInfo:
    """Credits the wallet for a PaymentIntent the browser just confirmed. The
    payment is re-verified against Stripe and credited at most once."""
    try:
        await stripe_service.confirm_wallet_topup(body.paymentIntentId, current_user.tenant_id, db)
    except stripe_service.BillingError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    return await _billing_info(current_user, db)

@router.get("/subscription-status", response_model=FESubscriptionStatus)
async def subscription_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FESubscriptionStatus:
    """Whether this workspace may use the product right now — for any role, so
    the dashboard can show agents/admins a block screen too (billing details
    themselves stay owner-only)."""
    from app.core.subscription_guard import is_subscription_usable

    subscription = await helpers.get_subscription(current_user.tenant_id, db)
    usable = await is_subscription_usable(subscription, db)
    expires = helpers.format_date(subscription.expires_at) if subscription is not None and subscription.expires_at else None
    return FESubscriptionStatus(usable=usable, expiresOn=expires, isOwner=(await resolve_role(current_user, db)) == TenantRole.owner)

@router.post("/billing/wallet/topup", response_model=FEWalletTopupResponse)
async def start_wallet_topup(
    body: FEWalletTopupRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEWalletTopupResponse:
    """Creates a one-time Stripe Checkout Session that credits
    Tenant.balance_usd on completion — separate from the subscription
    checkout above. See stripe_service.create_wallet_topup_checkout_session
    and billing_webhook.py's checkout.session.completed handler."""
    tenant = await helpers.get_tenant(current_user, db)
    frontend_url = settings.FRONTEND_URL.rstrip("/")
    try:
        checkout_url = await stripe_service.create_wallet_topup_checkout_session(
            tenant, current_user, body.amountUsd,
            success_url=f"{frontend_url}/dashboard/settings?tab=billing&topup=success",
            cancel_url=f"{frontend_url}/dashboard/settings?tab=billing&topup=cancelled",
            db=db,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return FEWalletTopupResponse(checkoutUrl=checkout_url)

_WALLET_TRANSACTIONS_PAGE_SIZE = 10

@router.get("/billing/wallet/transactions", response_model=FEWalletTransactionsResponse)
async def get_wallet_transactions(
    page: int = Query(1, ge=1),
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEWalletTransactionsResponse:
    """Paginated wallet ledger entries — top-ups and deductions — for the
    Billing tab's transaction history list, 10 per page (1-indexed)."""
    from app.models.wallet_transaction import WalletTransaction

    total = await db.scalar(
        select(func.count()).select_from(WalletTransaction)
        .where(WalletTransaction.tenant_id == current_user.tenant_id)
    ) or 0

    result = await db.execute(
        select(WalletTransaction)
        .where(WalletTransaction.tenant_id == current_user.tenant_id)
        .order_by(WalletTransaction.created_at.desc())
        .offset((page - 1) * _WALLET_TRANSACTIONS_PAGE_SIZE)
        .limit(_WALLET_TRANSACTIONS_PAGE_SIZE)
    )
    rows = result.scalars().all()
    return FEWalletTransactionsResponse(
        transactions=[
            FEWalletTransaction(
                id=str(t.id), type=t.type, amountUsd=float(t.amount_usd),
                balanceAfterUsd=float(t.balance_after) if t.balance_after is not None else None,
                createdAt=helpers._as_aware(t.created_at).isoformat(),
            )
            for t in rows
        ],
        total=total,
        page=page,
        pageSize=_WALLET_TRANSACTIONS_PAGE_SIZE,
    )

# ── API keys ──────────────────────────────────────────────────────────────────

@router.get("/api-keys", response_model=List[FEApiKey])
async def list_api_keys(
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> List[FEApiKey]:
    result = await db.execute(
        select(ApiKey)
        .where(ApiKey.tenant_id == current_user.tenant_id, ApiKey.is_revoked == False)
        .order_by(ApiKey.created_at.desc())
    )
    return [
        FEApiKey(
            id=str(k.id),
            label=k.label,
            maskedKey=k.masked_key,
            createdLabel=f"Created {helpers.format_date(k.created_at)}",
        )
        for k in result.scalars().all()
    ]

@router.post("/api-keys", response_model=FECreateApiKeyResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_api_key(
    request: Request,
    body: FECreateApiKeyRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FECreateApiKeyResponse:
    raw_key = helpers.generate_workspace_api_key()
    loop = asyncio.get_event_loop()
    key_hash = await loop.run_in_executor(None, hash_password, raw_key)

    record = ApiKey(
        tenant_id=current_user.tenant_id,
        label=body.label.strip(),
        key_hash=key_hash,
        masked_key=helpers.mask_key(raw_key),
    )
    db.add(record)
    await db.flush()
    await db.refresh(record)

    return FECreateApiKeyResponse(
        rawKey=raw_key,
        key=FEApiKey(
            id=str(record.id),
            label=record.label,
            maskedKey=record.masked_key,
            createdLabel="Created just now",
        ),
    )

@router.delete("/api-keys/{key_id}", response_model=FESuccessResponse)
async def revoke_api_key(
    key_id: str,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FESuccessResponse:
    try:
        kid = uuid.UUID(key_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found.")

    result = await db.execute(
        select(ApiKey).where(ApiKey.id == kid, ApiKey.tenant_id == current_user.tenant_id)
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found.")

    record.is_revoked = True
    await db.flush()
    return FESuccessResponse()

# ── Team / RBAC ───────────────────────────────────────────────────────────────

def _member_is_online(last_seen_at) -> bool:
    if last_seen_at is None:
        return False
    seen = last_seen_at if last_seen_at.tzinfo else last_seen_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - seen) < timedelta(
        seconds=settings.PRESENCE_ONLINE_WINDOW_SECONDS
    )

@router.get("/members", response_model=FETeamRoster)
async def list_members(
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> FETeamRoster:
    """The workspace's team: members (with role + online state) and pending
    invites, plus the plan's seat quota. Owner/admin only — agents don't get
    to enumerate teammates' emails."""
    rows = await db.execute(
        select(TenantUser.role, TenantUser.last_seen_at, User.id, User.full_name, User.email)
        .join(User, User.id == TenantUser.user_id)
        .where(TenantUser.tenant_id == current_user.tenant_id)
    )
    members = [
        FEMember(
            id=str(uid), name=name or "", email=email, role=role.value,
            online=_member_is_online(last_seen),
        )
        for role, last_seen, uid, name, email in rows.all()
    ]
    if not members:
        # Pre-backfill fallback: treat the caller as owner.
        members = [FEMember(
            id=str(current_user.id), name=current_user.full_name or "",
            email=current_user.email, role="owner", online=True,
        )]

    invite_rows = await db.execute(
        select(Invite).where(
            Invite.tenant_id == current_user.tenant_id,
            Invite.accepted_at.is_(None),
            Invite.revoked_at.is_(None),
        ).order_by(Invite.created_at.desc())
    )
    pending = [
        FEPendingInvite(
            id=str(inv.id), email=inv.email, role=inv.role.value,
            invitedLabel=helpers.time_ago(inv.created_at),
        )
        for inv in invite_rows.scalars().all()
    ]

    ent = await team_service._entitlements_for_tenant(current_user.tenant_id, db)
    agents_used = await team_service.count_active_agents(current_user.tenant_id, db)
    return FETeamRoster(
        members=members, pendingInvites=pending,
        agentsUsed=agents_used, agentsLimit=ent.max_agents,
    )

@router.post("/members/invite", response_model=FEPendingInvite, status_code=status.HTTP_201_CREATED)
@limiter.limit("3/minute")
async def invite_member(
    request: Request,
    body: FEInviteRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEPendingInvite:
    await team_service.create_invite(
        current_user.tenant_id, str(body.email), current_user.id, db,
        role=TenantRole(body.role),
    )
    # Return the freshly-created pending invite for the UI.
    result = await db.execute(
        select(Invite).where(
            Invite.tenant_id == current_user.tenant_id,
            Invite.email == str(body.email).lower().strip(),
            Invite.accepted_at.is_(None),
            Invite.revoked_at.is_(None),
        ).order_by(Invite.created_at.desc())
    )
    inv = result.scalars().first()
    return FEPendingInvite(
        id=str(inv.id), email=inv.email, role=inv.role.value,
        invitedLabel=helpers.time_ago(inv.created_at),
    )

@router.delete("/members/invites/{invite_id}", response_model=FESuccessResponse)
async def revoke_member_invite(
    invite_id: str,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FESuccessResponse:
    try:
        iid = uuid.UUID(invite_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found.")
    await team_service.revoke_invite(iid, current_user.tenant_id, db)
    return FESuccessResponse()

@router.delete("/members/{user_id}", response_model=FESuccessResponse)
async def remove_member(
    user_id: str,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FESuccessResponse:
    """Remove an agent from the workspace. Owners can't remove themselves here."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found.")
    if uid == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You can't remove yourself.",
        )
    membership = await db.execute(
        select(TenantUser).where(
            TenantUser.tenant_id == current_user.tenant_id, TenantUser.user_id == uid
        )
    )
    tu = membership.scalar_one_or_none()
    if tu is None or tu.role == TenantRole.owner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found.")

    member = await db.execute(select(User).where(User.id == uid))
    member_user = member.scalar_one_or_none()
    if member_user is not None:
        # Kill their sessions immediately and free any chats they were handling.
        member_user.token_version = (member_user.token_version or 0) + 1
        member_user.is_active = False
        await revoke_all_refresh_tokens(member_user.id, db)
        invalidate_user_cache(member_user.id)
    await db.execute(
        _sa_update(Conversation)
        .where(Conversation.assigned_user_id == uid)
        .values(assigned_user_id=None, is_live=False)
    )
    await db.delete(tu)
    await db.flush()
    return FESuccessResponse()

@router.put("/members/{user_id}/role", response_model=FEMember)
@limiter.limit("20/minute")
async def change_member_role(
    request: Request,
    user_id: str,
    body: FEChangeRoleRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FEMember:
    """Owner-only: switch a teammate between admin and agent. Never grants or
    alters the owner role, and an owner can't change their own role."""
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found.")
    tu = await team_service.change_member_role(
        current_user.tenant_id, current_user.id, uid, TenantRole(body.role), db
    )
    member = (await db.execute(select(User).where(User.id == uid))).scalar_one()
    return FEMember(
        id=str(member.id), name=member.full_name or "", email=member.email,
        role=tu.role.value, online=_member_is_online(tu.last_seen_at),
    )

# ── Security (post-quantum) ───────────────────────────────────────────────────

def _security_settings(tenant: Tenant) -> FESecuritySettings:
    return FESecuritySettings(
        pqEnabled=bool(tenant.pq_encryption_enabled),
        fileEncryptionAvailable=pq_crypto.file_encryption_available(),
        tokenSigningAvailable=pq_crypto.token_signing_available(),
        platformEnforced=bool(
            settings.PQ_FILE_ENCRYPTION_ENABLED or settings.PQ_WIDGET_TOKEN_SIGNING_ENABLED
        ),
    )

@router.get("/security", response_model=FESecuritySettings)
async def get_security_settings(
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> FESecuritySettings:
    tenant = await helpers.get_tenant(current_user, db)
    return _security_settings(tenant)

@router.put("/security", response_model=FESecuritySettings)
async def update_security_settings(
    body: FEUpdateSecurityRequest,
    current_user: User = Depends(require_owner),
    db: AsyncSession = Depends(get_db),
) -> FESecuritySettings:
    """Owner-only per-workspace opt-in to post-quantum hardening. Only affects
    NEW uploads and NEW widget sessions; existing files and sessions keep
    working either way (blobs/tokens are self-describing)."""
    if body.pqEnabled and not (
        pq_crypto.file_encryption_available() or pq_crypto.token_signing_available()
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Post-quantum keys aren't provisioned on this platform yet.",
        )
    tenant = await helpers.get_tenant(current_user, db)
    tenant.pq_encryption_enabled = body.pqEnabled
    await db.flush()
    helpers.invalidate_all_widget_tenant_cache()
    return _security_settings(tenant)
