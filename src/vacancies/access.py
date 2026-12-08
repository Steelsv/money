from __future__ import annotations

from typing import Optional

from src.vacancies.storage import AccessDecision, VacancyStorage, normalize_username


async def evaluate_user_access(
    storage: VacancyStorage,
    telegram_id: int,
    username: Optional[str],
    full_name: Optional[str],
    admin_user_id: Optional[int],
) -> AccessDecision:
    """Evaluate and update user access state for the remote vacancies module."""
    norm_username = normalize_username(username)

    if admin_user_id is not None and telegram_id == admin_user_id:
        user = await storage.upsert_user(
            telegram_id=telegram_id,
            username=norm_username,
            full_name=full_name,
            role="admin",
            access_status="approved",
        )
        user_filter = await storage.ensure_default_filter(telegram_id)
        return AccessDecision(
            user=user,
            access_status="approved",
            should_notify_admin=False,
            user_filter=user_filter,
        )

    existing = await storage.get_user(telegram_id)
    if existing is not None:
        if existing.username != norm_username or (full_name is not None and existing.full_name != full_name):
            existing = await storage.upsert_user(
                telegram_id=telegram_id,
                username=norm_username,
                full_name=full_name,
                role=existing.role,
                access_status=existing.access_status,
            )

        if existing.access_status == "banned":
            return AccessDecision(
                user=existing,
                access_status="banned",
                should_notify_admin=False,
            )

        if existing.access_status == "approved":
            user_filter = await storage.ensure_default_filter(telegram_id)
            return AccessDecision(
                user=existing,
                access_status="approved",
                should_notify_admin=False,
                user_filter=user_filter,
            )

        # Pending user: check if an invite/whitelist appeared or registration opened
        reg_mode = await storage.get_setting("registration_mode", "invite_only")
        has_invite = bool(norm_username and await storage.consume_invite(norm_username))
        has_preapproved = bool(
            norm_username and await storage.is_preapproved_username(norm_username)
        )
        if has_preapproved and norm_username:
            await storage.remove_preapproved_username(norm_username)
        if has_invite or has_preapproved or reg_mode == "open":
            updated = await storage.set_user_access(telegram_id, "approved")
            user_obj = updated or existing
            user_filter = await storage.ensure_default_filter(telegram_id)
            return AccessDecision(
                user=user_obj,
                access_status="approved",
                should_notify_admin=False,
                user_filter=user_filter,
            )

        return AccessDecision(
            user=existing,
            access_status="pending",
            should_notify_admin=not existing.admin_notified,
        )

    # New user
    reg_mode = await storage.get_setting("registration_mode", "invite_only")
    has_invite = bool(norm_username and await storage.consume_invite(norm_username))
    has_preapproved = bool(
        norm_username and await storage.is_preapproved_username(norm_username)
    )
    if has_preapproved and norm_username:
        await storage.remove_preapproved_username(norm_username)
    if has_invite or has_preapproved or reg_mode == "open":
        user = await storage.upsert_user(
            telegram_id=telegram_id,
            username=norm_username,
            full_name=full_name,
            role="user",
            access_status="approved",
        )
        user_filter = await storage.ensure_default_filter(telegram_id)
        return AccessDecision(
            user=user,
            access_status="approved",
            should_notify_admin=False,
            user_filter=user_filter,
        )

    user = await storage.upsert_user(
        telegram_id=telegram_id,
        username=norm_username,
        full_name=full_name,
        role="user",
        access_status="pending",
    )
    return AccessDecision(
        user=user,
        access_status="pending",
        should_notify_admin=True,
    )
