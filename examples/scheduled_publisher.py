"""Publish a photo every day at 18:00 (scheduler timezone) with a reusable task.

The job is stored in SQLite and refers to the task by name, so it survives
restarts. Run once with `python examples/scheduled_publisher.py`.
"""

from pathlib import Path

from instax import Bot
from instax.media import CaptionTemplate, HashtagCollection
from instax.utils.retry import RetryPolicy

bot = Bot({"scheduler": {"timezone": "Asia/Tehran"}, "instagram": {"session_file": "data/sessions/pub.json"}})
template = CaptionTemplate("Good evening from Tehran ({weekday}, {date})")
tags = HashtagCollection("city", ["tehran", "iran", "citylife", "evening"])


@bot.task
async def publish_daily_post():
    photo = Path("media/daily.jpg")
    if not photo.exists():
        bot.log.warning("media/daily.jpg missing, nothing to publish")
        return None
    result = await bot.instagram.publish_photo(path=photo, caption=template.render(), hashtags=tags.pick(4))
    return result.media_pk


@bot.listen("publish.progress")
async def progress(data):
    bot.log.info("publish stage: %s", data["stage"])


bot.scheduler.daily(time="18:00", task="publish_daily_post", retry=RetryPolicy(max_attempts=3, base_delay=300))
bot.scheduler.cron("0 9 1 * *", task="publish_daily_post", name="monthly-first-morning", priority=5)

if __name__ == "__main__":
    bot.run()
