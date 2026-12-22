"""Background scheduler — daily tasks for streak updates, XP resets, and notifications."""
import logging
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select, func, text

from app.core.database import AsyncSessionLocal

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone="UTC")


async def _daily_streak_update():
    """
    Run every day at midnight UTC:
    - Reset streak to 0 for users who didn't study yesterday
    - This is idempotent — safe to run multiple times
    """
    try:
        async with AsyncSessionLocal() as db:
            # Reset streak for users whose last activity was >1 day ago
            result = await db.execute(
                text("""
                    UPDATE users
                    SET streak_days = 0
                    WHERE is_active = true
                      AND streak_days > 0
                      AND (
                        last_active_date IS NULL
                        OR last_active_date < NOW() - INTERVAL '1 day 6 hours'
                      )
                """)
            )
            await db.commit()
            rows = result.rowcount
            if rows:
                logger.info("Daily streak reset: %d users lost their streak", rows)
    except Exception as e:
        logger.error("Daily streak update failed: %s", e)


async def _weekly_stats_snapshot():
    """
    Run every Monday at 2am UTC:
    - Log aggregate stats for monitoring
    """
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                text("""
                    SELECT
                        COUNT(*) FILTER (WHERE is_active) AS active_users,
                        COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '7 days') AS new_users_7d,
                        AVG(xp) AS avg_xp,
                        MAX(streak_days) AS max_streak
                    FROM users
                """)
            )
            row = result.fetchone()
            if row:
                logger.info(
                    "Weekly stats: active=%s new_7d=%s avg_xp=%.0f max_streak=%s",
                    row[0], row[1], row[2] or 0, row[3],
                )
    except Exception as e:
        logger.error("Weekly stats snapshot failed: %s", e)


async def _daily_flashcard_reminders():
    """
    Run daily at 09:00 UTC — notify users who have flashcards and/or SRS lesson
    reviews due but haven't studied today. One notification per qualifying user.
    """
    from app.models.models import User, FlashcardReview, LessonSrsItem, Notification
    from app.services.notification_service import notify_flashcards_due

    try:
        async with AsyncSessionLocal() as db:
            now = datetime.utcnow()
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

            # Active users who haven't studied today
            inactive_users = await db.execute(
                select(User.id)
                .where(
                    User.is_active == True,
                    (User.last_active_date == None) | (User.last_active_date < today_start),
                )
            )
            inactive_ids = [r[0] for r in inactive_users.all()]
            if not inactive_ids:
                return

            # Flashcard due counts
            fc_rows = await db.execute(
                select(
                    FlashcardReview.user_id,
                    func.count(FlashcardReview.flashcard_id).label("due_count"),
                )
                .where(
                    FlashcardReview.user_id.in_(inactive_ids),
                    FlashcardReview.next_review_at <= now,
                )
                .group_by(FlashcardReview.user_id)
            )
            fc_map: dict = {str(r.user_id): r.due_count for r in fc_rows.all()}

            # SRS lesson due counts
            srs_rows = await db.execute(
                select(
                    LessonSrsItem.user_id,
                    func.count(LessonSrsItem.id).label("srs_count"),
                )
                .where(
                    LessonSrsItem.user_id.in_(inactive_ids),
                    LessonSrsItem.next_review_at <= now,
                )
                .group_by(LessonSrsItem.user_id)
            )
            srs_map: dict = {str(r.user_id): r.srs_count for r in srs_rows.all()}

            # Union of users who have anything due
            all_due_ids = set(fc_map) | set(srs_map)
            if not all_due_ids:
                return

            # User details for email
            user_rows = await db.execute(
                select(User).where(User.id.in_(inactive_ids))
            )
            users_map = {str(u.id): u for u in user_rows.scalars().all()}

            notified = 0
            for uid_str in all_due_ids:
                # Skip if already sent a study notification today
                existing = await db.execute(
                    select(Notification).where(
                        Notification.user_id == users_map[uid_str].id,
                        Notification.type == "flashcard_due",
                        Notification.created_at >= today_start,
                    )
                )
                if existing.scalar_one_or_none():
                    continue

                due_count = fc_map.get(uid_str, 0)
                srs_due   = srs_map.get(uid_str, 0)

                await notify_flashcards_due(db, users_map[uid_str].id, due_count + srs_due)
                notified += 1

                u = users_map.get(uid_str)
                if u and u.email and (u.preferences or {}).get("email_notifications", True):
                    from app.services.email_service import send_flashcard_reminder
                    try:
                        await send_flashcard_reminder(
                            to_email=u.email,
                            first_name=u.first_name or "",
                            due_count=due_count,
                            streak_days=u.streak_days or 0,
                            srs_due=srs_due,
                        )
                    except Exception as email_err:
                        logger.warning("Study reminder email failed for %s: %s", u.email, email_err)

            if notified:
                await db.commit()
                logger.info("Study reminders sent to %d users", notified)
    except Exception as e:
        logger.error("Daily flashcard reminders failed: %s", e)


async def _nightly_plan_refresh():
    """
    Run nightly at 03:00 UTC — invalidate cached study plans for active users
    so their next request gets a freshly computed adaptive plan.
    """
    from app.core.redis_client import get_redis
    try:
        redis = await get_redis()
        # Scan for all study_plan:* keys and delete them
        cursor = 0
        deleted = 0
        while True:
            cursor, keys = await redis.scan(cursor, match="study_plan:*", count=100)
            if keys:
                await redis.delete(*keys)
                deleted += len(keys)
            if cursor == 0:
                break
        if deleted:
            logger.info("Nightly plan refresh: invalidated %d cached study plans", deleted)
    except Exception as e:
        logger.error("Nightly plan refresh failed: %s", e)


async def _evening_streak_reminder():
    """
    Run daily at 20:00 UTC — warn users with an active streak who haven't
    studied yet today, giving them time to maintain it before midnight reset.
    """
    from app.models.models import User, Notification
    try:
        async with AsyncSessionLocal() as db:
            now = datetime.utcnow()
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

            # Users with streak > 0 who haven't been active today
            at_risk = await db.execute(
                select(User).where(
                    User.is_active == True,
                    User.streak_days > 0,
                    (User.last_active_date == None) | (User.last_active_date < today_start),
                )
            )
            users_at_risk = at_risk.scalars().all()

            notified = 0
            for u in users_at_risk:
                # Avoid duplicate evening notifications
                existing = await db.execute(
                    select(Notification).where(
                        Notification.user_id == u.id,
                        Notification.type == "streak_reminder",
                        Notification.created_at >= today_start,
                    )
                )
                if existing.scalar_one_or_none():
                    continue

                db.add(Notification(
                    user_id=u.id,
                    type="streak_reminder",
                    title="Don't lose your streak!",
                    body=f"You have a {u.streak_days}-day streak — study something today to keep it going.",
                ))
                notified += 1

                # Email reminder if enabled
                if u.email and (u.preferences or {}).get("email_notifications", True):
                    from app.services.email_service import send_streak_at_risk
                    try:
                        await send_streak_at_risk(
                            to_email=u.email,
                            first_name=u.first_name or "",
                            streak_days=u.streak_days or 0,
                        )
                    except Exception as email_err:
                        logger.warning("Streak email failed for %s: %s", u.email, email_err)

            if notified:
                await db.commit()
                logger.info("Evening streak reminders sent to %d users", notified)
    except Exception as e:
        logger.error("Evening streak reminder failed: %s", e)


async def _news_pipeline_job():
    """Run every 6 hours — fetch and translate new medical news."""
    try:
        from app.services.news_pipeline import run_news_pipeline
        count = await run_news_pipeline(days_back=2)
        logger.info("News pipeline job done: %d new articles", count)
    except Exception as e:
        logger.error("News pipeline job failed: %s", e)


async def _tg_daily_checkin_job():
    """Run every hour — send daily check-in to opted-in Telegram users whose time matches."""
    from app.core.redis_client import get_redis
    from app.api.v1.routes.telegram import send_checkin_message
    import json
    from datetime import datetime, timezone

    try:
        redis     = await get_redis()
        now_hour  = datetime.now(timezone.utc).strftime("%H")
        cursor    = 0
        sent      = 0
        while True:
            cursor, keys = await redis.scan(cursor, match="tg_checkin:*", count=200)
            for key in keys:
                raw = await redis.get(key)
                if not raw:
                    continue
                data      = json.loads(raw)
                ci_hour   = data.get("time", "08:00").split(":")[0].zfill(2)
                if ci_hour != now_hour:
                    continue
                chat_id   = int(key.decode().split(":")[-1])
                lang      = data.get("lang", "en")
                # Avoid double-sending (check sent-flag with 1h TTL)
                sent_key  = f"tg_ci_sent:{chat_id}:{datetime.now(timezone.utc).strftime('%Y%m%d')}"
                if await redis.exists(sent_key):
                    continue
                try:
                    await send_checkin_message(chat_id, lang)
                    await redis.set(sent_key, "1", ex=3600 * 25)
                    sent += 1
                except Exception as e:
                    logger.warning("TG check-in send error for %s: %s", chat_id, e)
            if cursor == 0:
                break
        if sent:
            logger.info("TG daily check-in: sent to %d users", sent)
    except Exception as e:
        logger.error("TG daily check-in job failed: %s", e)


async def _tg_med_reminders_job():
    """Run every 5 minutes — fire medication reminders from sorted-set queue."""
    from app.core.redis_client import get_redis
    from app.api.v1.routes.telegram import send_message
    import json
    from datetime import datetime, timezone, timedelta

    try:
        redis = await get_redis()
        now   = datetime.now(timezone.utc).timestamp()
        # Get all reminders due up to now
        due   = await redis.zrangebyscore("tg_reminder_queue", 0, now)
        if not due:
            return
        fired = 0
        for entry_bytes in due:
            entry = json.loads(entry_bytes)
            chat_id  = entry["chat_id"]
            med      = entry["med"]
            time_str = entry["time"]
            try:
                await send_message(chat_id,
                    f"💊 *Medication reminder*\n\nTime to take: *{med}*\n_{time_str} UTC_")
                fired += 1
            except Exception as e:
                logger.warning("TG reminder send error for %s: %s", chat_id, e)

            # Re-schedule for tomorrow
            await redis.zrem("tg_reminder_queue", entry_bytes)
            h, m = map(int, time_str.split(":"))
            tomorrow = datetime.now(timezone.utc).replace(
                hour=h, minute=m, second=0, microsecond=0
            ) + timedelta(days=1)
            new_entry = json.dumps({"chat_id": chat_id, "med": med, "time": time_str})
            await redis.zadd("tg_reminder_queue", {new_entry: tomorrow.timestamp()})

        if fired:
            logger.info("TG medication reminders fired: %d", fired)
    except Exception as e:
        logger.error("TG medication reminders job failed: %s", e)


async def _tg_weekly_digest_job():
    """Run every Sunday 18:00 UTC — send weekly health summary to active users."""
    from app.core.redis_client import get_redis
    from app.api.v1.routes.telegram import send_message, get_profile, TRACKER_UNITS
    import json
    from datetime import datetime, timezone, timedelta

    try:
        redis   = await get_redis()
        members = await redis.smembers("tg_active_users")
        if not members:
            return

        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        sent   = 0
        for member in members:
            try:
                chat_id = int(member)
                profile = await get_profile(chat_id)
                log     = profile.get("log", [])
                recent  = [e for e in log if e.get("date", "") >= cutoff]
                checkin = [e for e in profile.get("checkin_log", []) if e.get("date", "") >= cutoff]

                if not recent and not checkin:
                    continue

                # Category frequency
                cats: dict[str, int] = {}
                for e in recent:
                    cats[e.get("category", "general")] = cats.get(e.get("category", "general"), 0) + 1
                top = sorted(cats.items(), key=lambda x: -x[1])[:3]

                # Mood stats
                moods = [e.get("mood") for e in checkin if e.get("mood")]
                good_days = sum(1 for m in moods if m == "good")

                lines = ["📊 *Weekly Health Summary*\n"]
                if recent:
                    lines.append(f"🏥 Health check-ins this week: *{len(recent)}*")
                if moods:
                    lines.append(f"😊 Days feeling good: *{good_days}/{len(moods)}*")
                if top:
                    lines.append("\n*Most common concerns:*")
                    for cat, n in top:
                        flag = " ⚠️ *see a doctor if recurring*" if n >= 3 else ""
                        lines.append(f"  • {cat.title()} — {n}×{flag}")

                trackers = profile.get("trackers", {})
                if trackers:
                    lines.append("\n*Latest readings:*")
                    for metric, readings in trackers.items():
                        if readings:
                            r    = readings[-1]
                            unit = TRACKER_UNITS.get(metric, "")
                            lines.append(f"  • {metric.title()}: {r['value']} {unit} ({r['date']})")

                lines.append("\n_/report for full history · medmind.pro_")
                await send_message(chat_id, "\n".join(lines))
                sent += 1
            except Exception as e:
                logger.warning("TG weekly digest error for %s: %s", member, e)

        logger.info("TG weekly digest sent to %d users", sent)
    except Exception as e:
        logger.error("TG weekly digest job failed: %s", e)


async def _weekly_reviewer_digest():
    """Send weekly digest to all users with role='reviewer'.
    Reports: queue depth (passed articles awaiting review) + unresolved content feedback.
    """
    from sqlalchemy import select, func
    from app.core.database import AsyncSessionLocal
    from app.models.models import Article, ContentFeedback, User
    from app.services.email_service import send_reviewer_digest

    try:
        async with AsyncSessionLocal() as db:
            # Count articles in the queue
            queue_count = await db.scalar(
                select(func.count(Article.id)).where(
                    Article.is_published == True,
                    Article.review_status == "published",
                    Article.verification_status == "passed",
                )
            ) or 0

            # Count unresolved feedback
            feedback_count = await db.scalar(
                select(func.count(ContentFeedback.id)).where(
                    ContentFeedback.resolved == False
                )
            ) or 0

            # Fetch all active reviewers
            reviewers = (await db.execute(
                select(User).where(User.role == "reviewer", User.is_active == True)
            )).scalars().all()

            if not reviewers:
                logger.info("Reviewer digest: no active reviewers to notify")
                return

            for reviewer in reviewers:
                try:
                    await send_reviewer_digest(
                        to_email=reviewer.email,
                        reviewer_name=f"{reviewer.first_name or ''} {reviewer.last_name or ''}".strip() or reviewer.email,
                        queue_count=queue_count,
                        feedback_count=feedback_count,
                    )
                except Exception as e:
                    logger.warning("Reviewer digest email failed for %s: %s", reviewer.email, e)

            logger.info(
                "Reviewer digest sent to %d reviewers (queue=%d, feedback=%d)",
                len(reviewers), queue_count, feedback_count,
            )
    except Exception as e:
        logger.error("Weekly reviewer digest job failed: %s", e)


async def _analytics_retention_job():
    """First of month 03:00 UTC — aggregate analytics_events older than 12 months into
    analytics_daily_agg, then delete the raw events. Keeps dashboard working on old data."""
    try:
        async with AsyncSessionLocal() as db:
            # Aggregate into daily_agg
            await db.execute(text("""
                INSERT INTO analytics_daily_agg (date, event_type, platform, event_count, unique_users)
                SELECT
                    DATE(created_at) AS date,
                    event_type,
                    COALESCE(platform, 'web') AS platform,
                    COUNT(*) AS event_count,
                    COUNT(DISTINCT user_id) AS unique_users
                FROM analytics_events
                WHERE created_at < NOW() - INTERVAL '12 months'
                GROUP BY DATE(created_at), event_type, COALESCE(platform, 'web')
                ON CONFLICT (date, event_type, platform) DO UPDATE
                    SET event_count  = analytics_daily_agg.event_count  + EXCLUDED.event_count,
                        unique_users = analytics_daily_agg.unique_users + EXCLUDED.unique_users
            """))
            result = await db.execute(text("""
                DELETE FROM analytics_events
                WHERE created_at < NOW() - INTERVAL '12 months'
            """))
            await db.commit()
            deleted = result.rowcount if hasattr(result, "rowcount") else "?"
            logger.info("Analytics retention: deleted %s raw events (>12 months)", deleted)
    except Exception as e:
        logger.error("Analytics retention job failed: %s", e)


async def _study_plan_morning_reminder():
    """Daily 08:00 UTC — notify users with an active exam plan about today's task."""
    from app.models.models import ExamPlan, ExamPlanCompletion, Notification, User
    from app.services.study_planner import generate_plan, get_today_task
    try:
        async with AsyncSessionLocal() as db:
            now = datetime.utcnow()
            today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            today_end = today_start + timedelta(days=1)

            plans_result = await db.execute(
                select(ExamPlan).where(
                    ExamPlan.status == "active",
                    ExamPlan.exam_date >= today_start,
                )
            )
            plans = plans_result.scalars().all()

            notified = 0
            for plan in plans:
                # Skip if already completed today
                comp = await db.execute(
                    select(ExamPlanCompletion).where(
                        ExamPlanCompletion.plan_id == plan.id,
                        ExamPlanCompletion.task_date >= today_start,
                        ExamPlanCompletion.task_date < today_end,
                    )
                )
                if comp.scalar_one_or_none():
                    continue

                tasks = plan.plan_cache or generate_plan(plan.exam_date.date(), plan.daily_minutes)
                today_task = get_today_task(tasks)
                if not today_task or today_task["task_type"] in ("exam_day",):
                    continue

                # Skip if already notified today
                existing = await db.execute(
                    select(Notification).where(
                        Notification.user_id == plan.user_id,
                        Notification.type == "study_plan_reminder",
                        Notification.created_at >= today_start,
                    )
                )
                if existing.scalar_one_or_none():
                    continue

                task_label = today_task["task_type"].replace("_", " ").title()
                body = (
                    f"Today's task: {task_label}"
                    + (f" — {today_task['questions']} questions" if today_task["questions"] > 0 else "")
                    + f" ({today_task['days_to_exam']} days to exam)"
                )
                notif = Notification(
                    user_id=plan.user_id,
                    type="study_plan_reminder",
                    title="Study Plan — Today's Task",
                    body=body,
                    data={"link": "/nurses/nclex?tab=plan", "task_type": today_task["task_type"]},
                )
                db.add(notif)
                notified += 1

            await db.commit()
            if notified:
                logger.info("Study plan reminders sent: %d", notified)
    except Exception as e:
        logger.error("Study plan morning reminder failed: %s", e)


async def _enrich_nclex_rationales_job() -> None:
    """Enrich NCLEX questions missing rationales (50 per run)."""
    try:
        from app.scripts.enrich_nclex_rationales import run as enrich_run
        await enrich_run(max_questions=50)
    except Exception as exc:
        logger.error("enrich_nclex_rationales cron error: %s", exc)


async def _translate_nclex_es_job() -> None:
    """Translate enriched NCLEX rationales to Spanish (25 per run, every 30 min, using Cerebras)."""
    try:
        from app.scripts.translate_nclex_rationales import run as translate_run
        await translate_run(max_questions=25)
    except Exception as exc:
        logger.error("translate_nclex_rationales cron error: %s", exc)


async def _translate_gulf_ar_job() -> None:
    """Translate Gulf exam question rationales to Arabic (25 per run, every 30 min, using Cerebras)."""
    try:
        from app.scripts.translate_rationales_ar import run as translate_run
        await translate_run(max_questions=25)
    except Exception as exc:
        logger.error("translate_rationales_ar cron error: %s", exc)


async def _enrich_pubmed_refs_job() -> None:
    """Add per-question PubMed source references (30 per run, every hour at :25)."""
    try:
        from app.scripts.enrich_pubmed_refs import run as pubmed_run
        await pubmed_run(max_questions=30)
    except Exception as exc:
        logger.error("enrich_pubmed_refs cron error: %s", exc)


async def _enrich_article_sources_job() -> None:
    """Enrich articles without PubMed sources — 30 per run, every hour."""
    try:
        from app.scripts.enrich_article_sources import run as enrich_run
        count = await enrich_run(max_articles=30)
        if count:
            logger.info("Article source enrichment: %d articles enriched", count)
    except Exception as exc:
        logger.error("enrich_article_sources cron error: %s", exc)


async def _verify_articles_job() -> None:
    """Verify articles that have sources but are still pending — 40 per run, every hour."""
    try:
        from app.services.content_verifier import verify_article
        from app.models.models import Article
        from sqlalchemy import select, cast, func as sa_func
        from sqlalchemy.dialects.postgresql import JSONB as _JSONB

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Article)
                .where(
                    Article.is_published == True,
                    Article.verification_status == "pending",
                    Article.sources.isnot(None),
                    Article.sources != cast("[]", _JSONB),
                )
                .limit(40)
            )
            articles = result.scalars().all()

        if not articles:
            return

        logger.info("Article verification: processing %d articles", len(articles))
        verified = 0
        for article in articles:
            try:
                report = await verify_article(
                    article_id=str(article.id),
                    article_body=article.body or [],
                    sources=article.sources or [],
                )
                async with AsyncSessionLocal() as db:
                    a = await db.get(Article, article.id)
                    if not a:
                        continue
                    from datetime import datetime
                    a.verification_status = report["status"]
                    a.verification_report = report.get("report")
                    a.verified_at = datetime.utcnow()
                    await db.commit()
                verified += 1
            except Exception as exc:
                logger.error("Verification failed article=%s: %s", article.id, exc)

        logger.info("Article verification done: %d/%d", verified, len(articles))
    except Exception as exc:
        logger.error("verify_articles cron error: %s", exc)


async def _enrich_lesson_sources_job() -> None:
    """Enrich published lessons with structured PubMed sources (20 per run, every 2 hours)."""
    try:
        from app.scripts.enrich_lesson_sources import run as enrich_run
        count = await enrich_run(max_lessons=20)
        if count:
            logger.info("Lesson source enrichment: %d lessons enriched", count)
    except Exception as exc:
        logger.error("enrich_lesson_sources cron error: %s", exc)


async def _verify_lessons_job() -> None:
    """Verify lessons that have sources but are still pending (10 per run, every 2 hours)."""
    try:
        from app.services.content_verifier import verify_article
        from app.models.models import Lesson
        from sqlalchemy import select, cast
        from sqlalchemy.dialects.postgresql import JSONB as _JSONB

        def _lesson_to_text(content: dict) -> str:
            """Convert lesson content JSONB to plain text for claim extraction."""
            if not isinstance(content, dict):
                return ""
            parts: list[str] = []
            intro = content.get("intro", "")
            if isinstance(intro, str):
                parts.append(intro)
            for section in content.get("sections", []):
                if isinstance(section, dict):
                    heading = section.get("heading", "")
                    body = section.get("body", "")
                    if isinstance(heading, str):
                        parts.append(heading)
                    if isinstance(body, str):
                        parts.append(body)
            key_points = content.get("key_points", [])
            if isinstance(key_points, list):
                parts.extend(kp for kp in key_points if isinstance(kp, str))
            return " ".join(parts)

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Lesson)
                .where(
                    Lesson.status == "published",
                    Lesson.verification_status == "pending",
                    Lesson.sources.isnot(None),
                    Lesson.sources != cast("[]", _JSONB),
                )
                .limit(10)
            )
            lessons = result.scalars().all()

        if not lessons:
            return

        logger.info("Lesson verification: processing %d lessons", len(lessons))
        verified = 0
        for lesson in lessons:
            try:
                text = _lesson_to_text(lesson.content or {})
                # Reuse article verifier — it accepts any body as blocks; we pass
                # a single paragraph block to wrap the lesson text.
                body_blocks = [{"type": "p", "content": text}] if text.strip() else []
                report = await verify_article(
                    article_id=str(lesson.id),
                    article_body=body_blocks,
                    sources=lesson.sources or [],
                )
                async with AsyncSessionLocal() as db:
                    l = await db.get(Lesson, lesson.id)
                    if not l:
                        continue
                    from datetime import datetime
                    l.verification_status = report["status"]
                    l.verified_at = datetime.utcnow()
                    await db.commit()
                verified += 1
            except Exception as exc:
                logger.error("Verification failed lesson=%s: %s", lesson.id, exc)

        logger.info("Lesson verification done: %d/%d", verified, len(lessons))
    except Exception as exc:
        logger.error("verify_lessons cron error: %s", exc)


async def _verify_mcq_job() -> None:
    """Verify pending MCQ answers via multi-provider LLM (30 per run, every 30 min).

    Uses the same Groq→Cerebras→SambaNova→Gemini pool as translation_service
    so Groq rate limits don't stall the queue.
    """
    from app.services.translation_service import (
        _GROQ_KEYS, _CEREBRAS_KEYS, _SAMBANOVA_KEYS, _GEMINI_KEYS,
        _available, _rate_limited_until,
        _GROQ_URL, _CEREBRAS_URL, _SAMBANOVA_URL,
        _call_openai_compat, _call_gemini,
    )
    from app.models.models import MCQQuestion
    from sqlalchemy import select
    import json, re
    from datetime import datetime as _dt

    async def _ask_llm(prompt: str) -> str | None:
        """Single-question LLM call, provider chain Groq→Cerebras→SambaNova→Gemini."""
        chains = [
            (_GROQ_KEYS,      lambda k: _call_openai_compat(_GROQ_URL,      k, "openai/gpt-oss-20b", "", prompt)),
            (_CEREBRAS_KEYS,  lambda k: _call_openai_compat(_CEREBRAS_URL,  k, "qwen-3.8-27b",             "", prompt)),
            (_SAMBANOVA_KEYS, lambda k: _call_openai_compat(_SAMBANOVA_URL, k, "Meta-Llama-3.3-70B-Instruct", "", prompt)),
            (_GEMINI_KEYS,    lambda k: _call_gemini(k, "", prompt)),
        ]
        for keys, caller in chains:
            for key in _available(keys):
                try:
                    result = await caller(key)
                    if result:
                        return result
                except Exception:
                    pass
        return None

    def _build_prompt(q) -> str:
        options = q.options if isinstance(q.options, dict) else {}
        opts_text = "\n".join(f"{k}) {v}" for k, v in sorted(options.items()))
        rationale = ""
        if isinstance(q.rationales, dict) and q.correct in q.rationales:
            r = q.rationales[q.correct]
            rationale = f"\nRationale: {(r.get('text', r) if isinstance(r, dict) else str(r))[:400]}"
        return (
            "You are a senior medical educator. Is the stated correct answer accurate for this NCLEX question?\n\n"
            f"Question: {(q.question or '')[:600]}\n\nOptions:\n{opts_text}\n\n"
            f"Stated correct: {q.correct}) {options.get(q.correct, '')}\n"
            f"Explanation: {(q.explanation or '')[:400]}{rationale}\n\n"
            'Return ONLY JSON: {"correct": true|false, "confidence": 0.0-1.0, "issues": "<note or empty>"}'
        )

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(MCQQuestion)
                .where(
                    MCQQuestion.verification_status == "pending",
                    MCQQuestion.status == "active",
                )
                .order_by(MCQQuestion.created_at)
                .limit(50)
            )
            questions = result.scalars().all()

        if not questions:
            return

        verified = flagged = 0
        for q in questions:
            try:
                raw = await _ask_llm(_build_prompt(q))
                if not raw:
                    continue
                raw = raw.strip()
                if raw.startswith("```"):
                    raw = re.sub(r"```[a-z]*\n?", "", raw).strip().rstrip("`")
                data = json.loads(raw)
                is_correct = bool(data.get("correct", True))
                confidence = min(1.0, max(0.0, float(data.get("confidence", 0.8))))
                issues     = str(data.get("issues", ""))
                status     = "ai_verified" if (is_correct and confidence >= 0.6) else "flagged"
                report     = {"status": status, "confidence": confidence,
                              "issues": issues, "verified_at": _dt.utcnow().isoformat()}

                async with AsyncSessionLocal() as db2:
                    obj = await db2.get(MCQQuestion, q.id)
                    if obj:
                        obj.verification_status = status
                        obj.verification_report = report
                        await db2.commit()
                if status == "flagged":
                    flagged += 1
                else:
                    verified += 1
            except Exception as exc:
                logger.error("MCQ verify failed id=%s: %s", q.id, exc)

        logger.info("MCQ verification: %d ai_verified, %d flagged", verified, flagged)
    except Exception as exc:
        logger.error("verify_mcq cron error: %s", exc)


async def _qa_lesson_translations_job() -> None:
    """Score quality of done lesson translations that have no quality score yet (20 per run)."""
    from app.models.models import Lesson, LessonTranslation
    from app.services.content_verifier import check_translation_quality, _article_to_text
    from sqlalchemy import select

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(LessonTranslation)
                .where(
                    LessonTranslation.status == "done",
                    LessonTranslation.translation_quality.is_(None),
                )
                .order_by(LessonTranslation.lesson_id)
                .limit(20)
            )
            translations = result.scalars().all()

        if not translations:
            return

        scored = retranslate = 0
        for lt in translations:
            try:
                async with AsyncSessionLocal() as db2:
                    lesson = await db2.get(Lesson, lt.lesson_id)
                    if not lesson:
                        continue
                    en_text  = _article_to_text(lesson.content or [])
                    tr_text  = _article_to_text(lt.content_json or [])
                    if not en_text.strip() or not tr_text.strip():
                        # Mark as scored so the same rows are not re-selected
                        # forever; an empty translation goes back to the queue.
                        lt_obj = await db2.get(LessonTranslation, (lt.lesson_id, lt.locale))
                        if lt_obj:
                            if not tr_text.strip() and en_text.strip():
                                lt_obj.translation_quality = 0.0
                                lt_obj.status = "pending"
                                lt_obj.error_message = "QA: empty translation"
                                retranslate += 1
                            else:
                                lt_obj.translation_quality = 1.0
                            await db2.commit()
                        continue
                    qa = await check_translation_quality(
                        original_en=en_text[:3000],
                        translated=tr_text[:3000],
                        lang=lt.locale[:2],
                        article_id=str(lt.lesson_id),
                    )
                    quality = 0.0 if qa["failures"] else 1.0
                    # Weight by failure count
                    if qa["failures"]:
                        quality = max(0.0, 1.0 - len(qa["failures"]) * 0.25)

                    lt_obj = await db2.get(LessonTranslation, (lt.lesson_id, lt.locale))
                    if lt_obj:
                        lt_obj.translation_quality = quality
                        if quality < 0.6:
                            lt_obj.status = "pending"
                            lt_obj.error_message = f"QA failed: {qa['failures']}"
                            retranslate += 1
                        await db2.commit()
                    scored += 1
            except Exception as exc:
                logger.error("QA failed lesson=%s locale=%s: %s", lt.lesson_id, lt.locale, exc)

        logger.info("Lesson translation QA: %d scored, %d sent back for re-translation", scored, retranslate)
    except Exception as exc:
        logger.error("qa_lesson_translations cron error: %s", exc)


async def _retry_pending_lesson_translations_job() -> None:
    """Retry pending/failed lesson translations — 5 per run, every 30 min."""
    from app.models.models import Lesson, LessonTranslation
    from app.services.translation_service import _translate_lesson_one

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(LessonTranslation.lesson_id, LessonTranslation.locale)
                .where(LessonTranslation.status.in_(["pending", "failed"]))
                .order_by(LessonTranslation.lesson_id, LessonTranslation.locale)
                .limit(20)
            )
            pending_pairs = result.all()

        if not pending_pairs:
            return

        logger.info("Lesson translation retry: %d pending records", len(pending_pairs))
        done = 0
        for lesson_id, locale in pending_pairs:
            try:
                async with AsyncSessionLocal() as db:
                    lesson = await db.get(Lesson, lesson_id)
                    if not lesson:
                        continue
                    await _translate_lesson_one(lesson, locale, db)
                    done += 1
            except Exception as exc:
                logger.error("Retry failed lesson=%s locale=%s: %s", lesson_id, locale, exc)

        logger.info("Lesson translation retry done: %d/%d — %d still pending", done, len(pending_pairs), len(pending_pairs) - done)
    except Exception as exc:
        logger.error("retry_pending_lesson_translations cron error: %s", exc)


async def _generate_gulf_questions_job() -> None:
    """Generate Gulf-specific exam questions (15 per run, every 30 min, cycles slugs)."""
    try:
        from app.scripts.generate_gulf_questions import generate_for_slug, _count_existing_db, TARGET_PER_EXAM
        from app.data.exam_registry import GULF_EXAMS
        gulf_exams = {e["slug"]: e["name"] for e in GULF_EXAMS}
        for slug, name in gulf_exams.items():
            count = await _count_existing_db(slug)
            if count < TARGET_PER_EXAM:
                logger.info("Gulf cron: generating for %s (%d/%d)", slug, count, TARGET_PER_EXAM)
                await generate_for_slug(slug, name)
                return  # one slug per run to stay within rate limits
        logger.info("Gulf cron: all slugs at target — nothing to do")
    except Exception as exc:
        logger.error("generate_gulf_questions cron error: %s", exc)


async def _psychometrics_job() -> None:
    """V7: Nightly recompute of question stats from real user attempts."""
    try:
        from app.services.psychometrics import compute_all_stats
        async with AsyncSessionLocal() as db:
            report = await compute_all_stats(db)
            logger.info(
                "psychometrics_job: computed=%d health=%s",
                report["computed"], report["health_distribution"]
            )
    except Exception as exc:
        logger.error("psychometrics_job failed: %s", exc, exc_info=True)


async def _readiness_snapshot_job() -> None:
    """V7 Phase 3: snapshot readiness score for users whose exam is tomorrow."""
    import datetime as _dt
    from sqlalchemy import select
    from app.models.models import ExamPlan, ExamOutcome
    from app.services.readiness import compute_readiness

    try:
        tomorrow = (_dt.datetime.utcnow() + _dt.timedelta(days=1)).date()
        async with AsyncSessionLocal() as db:
            plans = (await db.execute(
                select(ExamPlan).where(
                    ExamPlan.status == "active",
                    ExamPlan.exam_date >= str(tomorrow),
                    ExamPlan.exam_date < str(tomorrow + _dt.timedelta(days=1)),
                )
            )).scalars().all()

            for plan in plans:
                # Check if we already have an outcome row for this plan
                existing = (await db.execute(
                    select(ExamOutcome).where(ExamOutcome.exam_plan_id == plan.id)
                )).scalar_one_or_none()
                if existing:
                    continue

                try:
                    readiness_data = await compute_readiness(plan.user_id, db)
                    score = readiness_data.get("score")
                except Exception:
                    score = None

                exam_slug = plan.exam_type or "nclex"
                outcome = ExamOutcome(
                    user_id=plan.user_id,
                    exam_plan_id=plan.id,
                    exam_slug=exam_slug,
                    exam_date=str(tomorrow),
                    readiness_at_exam=score,
                )
                db.add(outcome)

            await db.commit()
            logger.info("readiness_snapshot_job: processed %d exam plans for %s", len(plans), tomorrow)
    except Exception as exc:
        logger.error("readiness_snapshot_job failed: %s", exc, exc_info=True)


async def _community_percentile_job() -> None:
    """V7 Phase 5: nightly computation of community percentile cache.

    For each active user with ≥50 answers, compute accuracy per NCLEX category.
    Then for each category with ≥30 users, cache per-user percentiles.
    Cache key: community_pct:{exam_slug}:{user_id} (TTL 26 hours).
    Privacy: only aggregates; no individual identification in cache.
    """
    from sqlalchemy import select, func
    from collections import defaultdict
    from app.models.models import QuestionAttempt, MCQQuestion, User
    from app.core.cache import set_cached

    MIN_USER_ANSWERS = 50
    MIN_GROUP_SIZE = 30

    try:
        async with AsyncSessionLocal() as db:
            # Fetch all first attempts grouped by user+question
            rows = (await db.execute(
                select(
                    QuestionAttempt.user_id,
                    QuestionAttempt.question_id,
                    QuestionAttempt.is_correct,
                ).where(
                    QuestionAttempt.is_first_attempt == True,  # noqa: E712
                    QuestionAttempt.session_type.in_(["practice", "exam", "mock"]),
                )
            )).all()

            # Map question_id → category
            qids = list({r.question_id for r in rows})
            q_cats = (await db.execute(
                select(MCQQuestion.id, MCQQuestion.nclex_client_needs).where(
                    MCQQuestion.id.in_(qids)
                )
            )).all()
            q_cat_map = {str(q.id): (q.nclex_client_needs or "other") for q in q_cats}

            # Build per-user per-category accuracy: {user_id: {cat: {correct, total}}}
            user_cat: dict = defaultdict(lambda: defaultdict(lambda: {"correct": 0, "total": 0}))
            for r in rows:
                cat = q_cat_map.get(str(r.question_id), "other")
                user_cat[str(r.user_id)][cat]["total"] += 1
                if r.is_correct:
                    user_cat[str(r.user_id)][cat]["correct"] += 1

            # Filter users with enough answers
            qualified_users = {
                uid: cats for uid, cats in user_cat.items()
                if sum(v["total"] for v in cats.values()) >= MIN_USER_ANSWERS
            }

            if len(qualified_users) < MIN_GROUP_SIZE:
                logger.info("community_percentile_job: not enough qualified users (%d)", len(qualified_users))
                return

            # For each category, compute sorted accuracy list and derive percentiles
            all_cats = set()
            for cats in qualified_users.values():
                all_cats.update(cats.keys())

            cat_accuracies: dict = {}
            for cat in all_cats:
                acc_list = sorted([
                    (uid, cats[cat]["correct"] / cats[cat]["total"] * 100)
                    for uid, cats in qualified_users.items()
                    if cats.get(cat, {}).get("total", 0) >= 5
                ], key=lambda x: x[1])
                if len(acc_list) >= MIN_GROUP_SIZE:
                    cat_accuracies[cat] = acc_list

            # Cache per-user results
            for uid, cats in qualified_users.items():
                result_cats = []
                for cat, v in cats.items():
                    if v["total"] < 5:
                        continue
                    acc = v["correct"] / v["total"] * 100 if v["total"] > 0 else 0
                    if cat in cat_accuracies:
                        acc_list = cat_accuracies[cat]
                        rank = sum(1 for _, a in acc_list if a < acc)
                        pct = round(rank / len(acc_list) * 100, 1)
                        result_cats.append({
                            "category": cat,
                            "accuracy_pct": round(acc, 1),
                            "attempts": v["total"],
                            "percentile": pct,
                            "min_group_met": True,
                        })
                    else:
                        result_cats.append({
                            "category": cat,
                            "accuracy_pct": round(acc, 1),
                            "attempts": v["total"],
                            "percentile": None,
                            "min_group_met": False,
                        })

                payload = {"available": True, "categories": result_cats, "note": "Updated nightly."}
                await set_cached(f"community_pct:nclex:{uid}", payload, ttl=93600)  # 26h

            logger.info("community_percentile_job: cached percentiles for %d users across %d categories",
                        len(qualified_users), len(cat_accuracies))
    except Exception as exc:
        logger.error("community_percentile_job failed: %s", exc, exc_info=True)


async def _survey_reminder_job() -> None:
    """V7 Phase 3: send survey email to users 2 and 7 days after their exam date."""
    import datetime as _dt
    from sqlalchemy import select
    from app.models.models import ExamOutcome, User
    from app.services.email_service import send_exam_survey

    try:
        today = _dt.datetime.utcnow().date()
        day2 = str(today - _dt.timedelta(days=2))
        day7 = str(today - _dt.timedelta(days=7))

        async with AsyncSessionLocal() as db:
            # Find outcomes that need a survey reminder
            outcomes = (await db.execute(
                select(ExamOutcome).where(
                    ExamOutcome.reported_at.is_(None),
                    ExamOutcome.unsubscribed_from_survey == False,  # noqa: E712
                    ExamOutcome.survey_sent_count < 2,
                    ExamOutcome.exam_date.in_([day2, day7]),
                )
            )).scalars().all()

            sent = 0
            for outcome in outcomes:
                # Load user
                user = (await db.execute(
                    select(User).where(User.id == outcome.user_id)
                )).scalar_one_or_none()
                if not user:
                    continue

                # Decrypt email for sending
                try:
                    email = user.email  # may be encrypted; decrypt via property
                    first_name = user.first_name or ""
                except Exception:
                    continue

                reminder_number = outcome.survey_sent_count + 1
                await send_exam_survey(
                    to_email=email,
                    first_name=first_name,
                    exam_outcome_id=str(outcome.id),
                    exam_slug=outcome.exam_slug,
                    reminder_number=reminder_number,
                )
                outcome.survey_sent_count = reminder_number
                outcome.last_survey_sent_at = _dt.datetime.utcnow()
                db.add(outcome)
                sent += 1

            await db.commit()
            logger.info("survey_reminder_job: sent %d reminders", sent)
    except Exception as exc:
        logger.error("survey_reminder_job failed: %s", exc, exc_info=True)


def start_scheduler():
    """Start the background scheduler. Call from lifespan startup."""
    if scheduler.running:
        return

    # Daily at midnight UTC — streak reset
    scheduler.add_job(
        _daily_streak_update,
        trigger=CronTrigger(hour=0, minute=5, timezone="UTC"),
        id="daily_streak_reset",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Daily 05:00 UTC — dunning check (grace-period emails + downgrades)
    async def _dunning_wrapper():
        from app.services.billing import run_dunning_check
        await run_dunning_check()

    scheduler.add_job(
        _dunning_wrapper,
        trigger=CronTrigger(hour=5, minute=0, timezone="UTC"),
        id="dunning_check",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Weekly Sunday 03:30 UTC — Stripe subscription reconciliation
    async def _reconciliation_wrapper():
        from app.services.billing import run_subscription_reconciliation
        await run_subscription_reconciliation()

    scheduler.add_job(
        _reconciliation_wrapper,
        trigger=CronTrigger(day_of_week="sun", hour=3, minute=30, timezone="UTC"),
        id="stripe_reconciliation",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Daily 06:00 UTC — lifecycle email campaigns
    async def _lifecycle_wrapper():
        from app.services.lifecycle import run_all_campaigns
        await run_all_campaigns()

    scheduler.add_job(
        _lifecycle_wrapper,
        trigger=CronTrigger(hour=6, minute=0, timezone="UTC"),
        id="lifecycle_campaigns",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Daily 08:00 UTC — study plan morning reminder
    scheduler.add_job(
        _study_plan_morning_reminder,
        trigger=CronTrigger(hour=8, minute=0, timezone="UTC"),
        id="study_plan_morning_reminder",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Daily 09:00 UTC — flashcard reminders
    scheduler.add_job(
        _daily_flashcard_reminders,
        trigger=CronTrigger(hour=9, minute=0, timezone="UTC"),
        id="daily_flashcard_reminders",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Weekly Monday 02:00 UTC — stats snapshot
    scheduler.add_job(
        _weekly_stats_snapshot,
        trigger=CronTrigger(day_of_week="mon", hour=2, minute=0, timezone="UTC"),
        id="weekly_stats",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Nightly 03:00 UTC — invalidate study plan caches so plans refresh
    scheduler.add_job(
        _nightly_plan_refresh,
        trigger=CronTrigger(hour=3, minute=0, timezone="UTC"),
        id="nightly_plan_refresh",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Daily 20:00 UTC — evening streak reminders
    scheduler.add_job(
        _evening_streak_reminder,
        trigger=CronTrigger(hour=20, minute=0, timezone="UTC"),
        id="evening_streak_reminder",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Every 6 hours — fetch new medical news from PubMed, WHO, medRxiv
    scheduler.add_job(
        _news_pipeline_job,
        trigger=CronTrigger(hour="*/6", minute=30, timezone="UTC"),
        id="news_pipeline",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Weekly Monday 08:00 UTC — reviewer digest email
    scheduler.add_job(
        _weekly_reviewer_digest,
        trigger=CronTrigger(day_of_week="mon", hour=8, minute=0, timezone="UTC"),
        id="weekly_reviewer_digest",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Hourly — Telegram daily check-in (sends to users whose chosen time matches current hour)
    scheduler.add_job(
        _tg_daily_checkin_job,
        trigger=CronTrigger(minute=0, timezone="UTC"),
        id="tg_daily_checkin",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every 5 minutes — fire Telegram medication reminders
    from apscheduler.triggers.interval import IntervalTrigger
    scheduler.add_job(
        _tg_med_reminders_job,
        trigger=IntervalTrigger(minutes=5),
        id="tg_med_reminders",
        replace_existing=True,
        misfire_grace_time=120,
    )

    # Sunday 18:00 UTC — Telegram weekly health digest
    scheduler.add_job(
        _tg_weekly_digest_job,
        trigger=CronTrigger(day_of_week="sun", hour=18, minute=0, timezone="UTC"),
        id="tg_weekly_digest",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # 1st of each month 03:00 UTC — aggregate + purge analytics events >12 months
    scheduler.add_job(
        _analytics_retention_job,
        trigger=CronTrigger(day=1, hour=3, minute=0, timezone="UTC"),
        id="analytics_retention",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Every 30 min — enrich NCLEX questions missing rationales (50 per run, all key pools)
    scheduler.add_job(
        _enrich_nclex_rationales_job,
        trigger=CronTrigger(minute="*/30", timezone="UTC"),
        id="enrich_nclex_rationales",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every 30 min (offset +15) — translate enriched NCLEX rationales to Spanish
    scheduler.add_job(
        _translate_nclex_es_job,
        trigger=CronTrigger(minute="15,45", timezone="UTC"),
        id="translate_nclex_es",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every hour at :30 — enrich articles without PubMed sources (30 per run)
    scheduler.add_job(
        _enrich_article_sources_job,
        trigger=CronTrigger(minute="30", timezone="UTC"),
        id="enrich_article_sources",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # Every hour at :50 — verify articles that have sources (40 per run)
    scheduler.add_job(
        _verify_articles_job,
        trigger=CronTrigger(minute="50", timezone="UTC"),
        id="verify_articles",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # Every 2 hours at :35 — enrich lessons with PubMed sources (20 per run)
    scheduler.add_job(
        _enrich_lesson_sources_job,
        trigger=CronTrigger(minute="35", hour="*/2", timezone="UTC"),
        id="enrich_lesson_sources",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Every 2 hours at :55 — verify lessons that have sources (10 per run)
    scheduler.add_job(
        _verify_lessons_job,
        trigger=CronTrigger(minute="55", hour="*/2", timezone="UTC"),
        id="verify_lessons",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Every 15 min — verify pending MCQ answers via Groq/Cerebras (50 per run)
    scheduler.add_job(
        _verify_mcq_job,
        trigger=CronTrigger(minute="5,20,35,50", timezone="UTC"),
        id="verify_mcq",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every 30 min at :20/:50 — score translation quality for done lessons (20 per run)
    scheduler.add_job(
        _qa_lesson_translations_job,
        trigger=CronTrigger(minute="20,50", timezone="UTC"),
        id="qa_lesson_translations",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every 10 min — retry pending/failed lesson translations (20 per run)
    scheduler.add_job(
        _retry_pending_lesson_translations_job,
        trigger=IntervalTrigger(minutes=10),
        id="retry_pending_lesson_translations",
        replace_existing=True,
        misfire_grace_time=300,
    )

    # Every 30 min (offset +05) — generate Gulf-specific exam questions (one slug per run)
    scheduler.add_job(
        _generate_gulf_questions_job,
        trigger=CronTrigger(minute="5,35", timezone="UTC"),
        id="generate_gulf_questions",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every 30 min (offset +20) — translate Gulf questions to Arabic (10 per run)
    scheduler.add_job(
        _translate_gulf_ar_job,
        trigger=CronTrigger(minute="20,50", timezone="UTC"),
        id="translate_gulf_ar",
        replace_existing=True,
        misfire_grace_time=600,
    )

    # Every hour (offset :25) — enrich questions with per-question PubMed source refs
    scheduler.add_job(
        _enrich_pubmed_refs_job,
        trigger=CronTrigger(minute="25", timezone="UTC"),
        id="enrich_pubmed_refs",
        replace_existing=True,
        misfire_grace_time=1800,
    )

    # V7: Nightly 02:00 UTC — recompute psychometric stats for all questions
    scheduler.add_job(
        _psychometrics_job,
        trigger=CronTrigger(hour=2, minute=0, timezone="UTC"),
        id="psychometrics_nightly",
        replace_existing=True,
        misfire_grace_time=7200,
    )

    # V7 Phase 3: readiness snapshot at 22:00 UTC (day before exam)
    scheduler.add_job(
        _readiness_snapshot_job,
        trigger=CronTrigger(hour=22, minute=0, timezone="UTC"),
        id="readiness_snapshot_daily",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # V7 Phase 3: survey reminder at 10:00 UTC (2 days + 7 days after exam_date)
    scheduler.add_job(
        _survey_reminder_job,
        trigger=CronTrigger(hour=10, minute=0, timezone="UTC"),
        id="survey_reminder_daily",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # V7 Phase 5: nightly community percentile cache at 03:00 UTC
    scheduler.add_job(
        _community_percentile_job,
        trigger=CronTrigger(hour=3, minute=0, timezone="UTC"),
        id="community_percentile_nightly",
        replace_existing=True,
        misfire_grace_time=7200,
    )

    scheduler.start()
    logger.info("Background scheduler started (daily streak reset, weekly stats, news pipeline)")


def stop_scheduler():
    """Stop the scheduler. Call from lifespan shutdown."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Background scheduler stopped")
