from django.conf import settings
from opencensus.ext.azure.log_exporter import AzureLogHandler
from opencensus.ext.azure.trace_exporter import AzureExporter
from sentry_sdk.integrations.logging import ignore_logger

# the exporter logs an error whenever Application Insights refuses a record (for example, a url
# longer than it accepts); that is not a fault in the service and nothing can be done about it
# at the time, so it is kept out of Sentry; it is still logged
ignore_logger('opencensus.ext.azure.common.transport')


def tagging_processor(envelope):
    """
    Sets common tags for Azure Application Insights
    """
    envelope.tags['ai.cloud.location'] = settings.ENVIRONMENT
    envelope.tags['ai.cloud.role'] = f'mtp-{settings.APP}'
    envelope.tags['ai.application.ver'] = settings.APP_BUILD_TAG
    return True


class AppInsightsLogHandler(AzureLogHandler):
    """
    Django logging handler for Azure Application Insights
    """

    def __init__(self, **options):
        super().__init__(**options)
        super().add_telemetry_processor(tagging_processor)


class AppInsightsTraceExporter(AzureExporter):
    """
    Trace exporter for Azure Application Insights
    """

    def __init__(self, **options):
        super().__init__(**options)
        self.add_telemetry_processor(tagging_processor)
