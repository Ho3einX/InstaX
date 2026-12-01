"""An algorithm chain that classifies comments on your posts and suggests replies.

Suggestions go to the review queue; nothing is posted until you run
`approve <id>` in a DM to the bot or `instax review approve <id>`.
"""

from instax import Algorithm, Bot

bot = Bot()


@bot.algorithms
class Classify(Algorithm):
    triggers = ("comment.new",)
    priority = 100

    async def execute(self, context):
        result = context.classify(context.data.text)
        if result.is_spam:
            context.stop()  # nothing else runs for spam
        return result.label


@bot.algorithms
class SuggestAnswer(Algorithm):
    triggers = ("comment.new",)
    priority = 10
    conditions = [{"field": "text", "op": "regex", "value": r"[?\u061f]\s*$"}]

    async def execute(self, context):
        label = context.results.get("Classify")
        text = "Thanks! We sent you the details by DM." if label != "price_inquiry" else "Prices are in our bio."
        item = await context.suggest_comment_reply(context.data, text, reason=f"{label} question")
        return item.id


@bot.background(interval=900)
async def watch_comments():
    for comment in await bot.instagram.new_comments(media_amount=5):
        await bot.emit("comment.new", comment)


if __name__ == "__main__":
    bot.run()
