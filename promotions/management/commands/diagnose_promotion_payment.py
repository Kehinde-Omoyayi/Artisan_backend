"""Read-only diagnostics for one promotion checkout's DB, Celery and queue path.

Run from the API/worker release environment:
    python manage.py diagnose_promotion_payment <payment-uuid>

The command never calls Flutterwave or dispatches a payment task.
"""
from django.core.management.base import BaseCommand, CommandError

from Artisan_platform.celery import app as celery_app
from promotions.models import PromotionPayment


class Command(BaseCommand):
    help = "Inspect a promotion payment's persisted dispatch state and Celery payments worker availability."

    def add_arguments(self, parser):
        parser.add_argument("payment_id", help="PromotionPayment UUID")

    def handle(self, *args, **options):
        payment_id = options["payment_id"]
        try:
            payment = PromotionPayment.objects.select_related(
                "campaign__application", "campaign__artisan__user"
            ).get(pk=payment_id)
        except (PromotionPayment.DoesNotExist, ValueError) as exc:
            raise CommandError("Promotion payment was not found. No payment action was performed.") from exc

        celery_app.loader.import_default_modules()
        task_name = "promotions.tasks.initialize_promotion_payment"
        registered = task_name in celery_app.tasks
        route = (celery_app.conf.task_routes or {}).get(task_name, {})
        routed_queue = route.get("queue", "celery") if isinstance(route, dict) else "celery"

        self.stdout.write("PROMOTION PAYMENT")
        self.stdout.write(f"payment_id={payment.pk}")
        self.stdout.write(f"campaign_id={payment.campaign_id}")
        self.stdout.write(f"application_id={payment.campaign.application_id}")
        self.stdout.write(f"artisan_id={payment.campaign.artisan_id}")
        self.stdout.write(f"status={payment.status}")
        self.stdout.write(f"reference={payment.reference}")
        self.stdout.write(f"amount_kobo={payment.amount_kobo}")
        self.stdout.write(f"currency={payment.currency}")
        self.stdout.write(f"authorization_url_present={bool(payment.authorization_url)}")
        self.stdout.write(f"provider_transaction_id_present={bool(payment.provider_transaction_id)}")
        self.stdout.write(f"initialization_task_id={payment.initialization_task_id or '—'}")
        self.stdout.write(f"initialization_dispatch_attempts={payment.initialization_dispatch_attempts}")
        self.stdout.write(f"initialization_dispatch_started_at={payment.initialization_dispatch_started_at or '—'}")
        self.stdout.write(f"initialization_dispatched_at={payment.initialization_dispatched_at or '—'}")
        self.stdout.write(f"initialization_dispatch_error={payment.initialization_dispatch_error or '—'}")
        self.stdout.write(f"initialization_worker_received_at={payment.initialization_worker_received_at or '—'}")
        self.stdout.write(f"initialization_worker_finished_at={payment.initialization_worker_finished_at or '—'}")

        self.stdout.write("CELERY CONFIGURATION")
        self.stdout.write(f"task_name={task_name}")
        self.stdout.write(f"task_registered={registered}")
        self.stdout.write(f"task_route_queue={routed_queue}")
        if not registered:
            self.stderr.write(self.style.ERROR("The API process did not register the promotion initialization task."))

        broker_ok = False
        try:
            connection = celery_app.connection_for_write()
            connection.ensure_connection(max_retries=0)
            broker_ok = True
            connection.release()
        except Exception as exc:  # pragma: no cover - depends on live broker
            self.stderr.write(self.style.ERROR(f"broker_connection=FAILED ({type(exc).__name__}: {str(exc)[:250]})"))
        self.stdout.write(f"broker_connection={'OK' if broker_ok else 'FAILED'}")

        workers = None
        try:
            inspector = celery_app.control.inspect(timeout=3)
            active_queues = inspector.active_queues() if inspector else None
            workers = {
                worker: [item.get("name") for item in queues if isinstance(item, dict)]
                for worker, queues in (active_queues or {}).items()
            }
        except Exception as exc:  # pragma: no cover - depends on live workers
            self.stderr.write(self.style.WARNING(f"worker_inspection=UNAVAILABLE ({type(exc).__name__})"))
        payments_workers = [
            worker for worker, queues in (workers or {}).items() if routed_queue in queues
        ]
        self.stdout.write(f"worker_active_queues={workers if workers is not None else 'UNAVAILABLE'}")
        self.stdout.write(f"payments_queue_consumers={payments_workers if workers is not None else 'UNAVAILABLE'}")

        if not registered or not broker_ok or workers is None or not payments_workers:
            self.stderr.write(self.style.WARNING(
                "Dispatch/worker configuration is not fully verified in this runtime. "
                "This command is read-only and did not initialize or charge the payment."
            ))
        elif payment.status == PromotionPayment.Status.INITIALIZATION_PENDING and not payment.initialization_worker_received_at:
            self.stdout.write(self.style.WARNING(
                "Payment is still pending and no worker receipt is persisted. Review dispatch timestamps and API/worker logs; "
                "a subsequent checkout POST can safely re-publish a stale unreceived task."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                "The task is registered and a worker consumes its configured queue. Compare persisted dispatch and receipt timestamps to locate the last confirmed stage."
            ))
