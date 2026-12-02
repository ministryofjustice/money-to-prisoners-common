import logging
import unittest

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

import mtp_common.application_insights  # noqa: F401


class DroppingTransport(Transport):
    def capture_envelope(self, envelope):
        pass


class SentryTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.events = []
        # only the logging integration, so nothing else is patched for later tests
        sentry_sdk.init(
            dsn='https://public@sentry.example.com/1',
            transport=DroppingTransport(),
            before_send=self.collect_event,
            default_integrations=False,
            integrations=[LoggingIntegration()],
        )

    def tearDown(self):
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)
        super().tearDown()

    def collect_event(self, event, hint):
        self.events.append(event)
        return None

    def test_application_insights_refusing_records_is_not_sent_to_sentry(self):
        logging.getLogger('opencensus.ext.azure.common.transport').error(
            'Data drop %s: %s %s.', 400, 100, "Field 'url' on type 'RequestData' is too long"
        )
        self.assertEqual(self.events, [])

    def test_other_errors_are_still_sent_to_sentry(self):
        logging.getLogger('mtp').error('Something went wrong')
        self.assertEqual(len(self.events), 1)
