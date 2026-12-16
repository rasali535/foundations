"""Scheduled runner: starts independently of the web API and exits after dispatch."""
import asyncio
import os
from pathlib import Path
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv(Path(__file__).parent / '.env')


async def main():
    from services.notification_outbox import NotificationOutbox
    from services.booking_outcome_automation import BookingOutcomeAutomation
    from services.setmore_outcome_sync import SetmoreOutcomeSync
    from services.whatsapp_reminder_dispatcher import WhatsAppReminderDispatcher
    client = AsyncIOMotorClient(os.environ['MONGO_URL'], serverSelectionTimeoutMS=10000)
    try:
        db = client[os.environ.get('DB_NAME', 'foundations_db')]
        await NotificationOutbox.indexes(db)
        setmore_updates = await SetmoreOutcomeSync.reconcile_due(db)
        if setmore_updates:
            print(f'SETMORE_OUTCOMES updated={setmore_updates}')
        queued_outcomes = await BookingOutcomeAutomation.enqueue_due_prompts(db)
        if queued_outcomes:
            print(f'BOOKING_OUTCOMES queued={queued_outcomes}')
        flagged_outcomes = await BookingOutcomeAutomation.flag_unresolved_outcomes(db)
        if flagged_outcomes:
            print(f'BOOKING_OUTCOMES followup_required={flagged_outcomes}')
        await WhatsAppReminderDispatcher.dispatch_due(db)
    finally:
        client.close()


if __name__ == '__main__':
    asyncio.run(main())
