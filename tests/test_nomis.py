import datetime
import json
import socket
import ssl
from unittest import mock

from django.conf import settings
from django.core import cache as django_cache
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings
import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import ConnectionError, ConnectTimeout, HTTPError, SSLError
import responses
from urllib3.exceptions import MaxRetryError, ProtocolError, SSLError as TransportSSLError
from urllib3.util.retry import Retry as TransportRetry

from mtp_common import nomis
from mtp_common.auth import urljoin
from mtp_common.test_utils import silence_logger


def build_prison_api_v1_url(path):
    return urljoin(settings.HMPPS_PRISON_API_BASE_URL, '/api/v1', path, trailing_slash=False)


class RequestRetryTestCase(SimpleTestCase):
    """
    Tests related to the request_retry function.
    """

    def test_retries_successfully_after_exception(self):
        """
        Test that a successful request is automatically made after a failed one.
        The failed request triggers a ConnectionError.
        """
        url = 'https://example.com'
        successful_content = b'some content'

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                body=ConnectionError(),
            )
            rsps.add(
                responses.GET,
                url,
                body=successful_content,
                status=200,
            )

            response = nomis.request_retry('get', url, retries=1)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, successful_content)

    def test_retries_successfully_after_erroneous_status_code(self):
        """
        Test that a successful request is automatically made after a failed one.
        The failed request has a status_code in the retry_on_status.
        """
        url = 'https://example.com'
        successful_content = b'some content'

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                status=500,
            )
            rsps.add(
                responses.GET,
                url,
                body=successful_content,
                status=200,
            )

            response = nomis.request_retry('get', url, retries=1)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, successful_content)

    def test_retries_successfully_after_specific_erroneous_status_code(self):
        """
        Test that a successful request is automatically made after a failed one.
        The failed request has a status_code in the passed-in retry_on_status.
        """
        url = 'https://example.com'
        successful_content = b'some content'

        retry = nomis.Retry(1, retry_on_status=(423, ))
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                status=423,
            )
            rsps.add(
                responses.GET,
                url,
                body=successful_content,
                status=200,
            )

            response = nomis.request_retry('get', url, retries=retry)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, successful_content)

    def test_max_retries_exceeded_triggers_exception(self):
        """
        Test that the exception triggered by the last retry is propagated after retrying `retries` times.
        """
        url = 'https://example.com'
        retries = 2

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                body=ConnectionError(),
            )

            with self.assertRaises(ConnectionError):
                nomis.request_retry('get', url, retries=retries)
            self.assertEqual(len(rsps.calls), retries+1)

    def test_max_retries_exceeded_returns_status_code(self):
        """
        Test that the status_code returned by the last retry is propagated after retrying `retries` times.
        """
        url = 'https://example.com'
        retries = 2

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                status=500,
            )

            response = nomis.request_retry('get', url, retries=retries)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(len(rsps.calls), retries+1)

    def test_shouldnt_retry(self):
        """
        Test that if retries = 0, the function doesn't retry following a failed request.
        """
        url = 'https://example.com'

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                status=500,
            )

            response = nomis.request_retry('get', url, retries=0)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(len(rsps.calls), 1)

    def test_shouldnt_retry_if_status_code_ignored(self):
        """
        Test that the function doesn't retry if the status code of the first attempt is not
        in the retry_on_status list even when `retries` > 0.
        """
        url = 'https://example.com'

        retry = nomis.Retry(1, retry_on_status=(401, ))
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                url,
                status=500,
            )

            response = nomis.request_retry('get', url, retries=retry)
            self.assertEqual(response.status_code, 500)
            self.assertEqual(len(rsps.calls), 1)


class BaseTestCase(SimpleTestCase):
    """
    Base class for testing Prison API (i.e. NOMIS).
    """

    def setUp(self):
        django_cache.cache.clear()

    def _mock_successful_auth_request(self, rsps, token='my-token'):
        rsps.add(
            responses.POST,
            urljoin(
                settings.HMPPS_AUTH_BASE_URL,
                '/oauth/token?grant_type=client_credentials',
                trailing_slash=False,
            ),
            json={
                'access_token': token,
                'expires_in': 3600,
            },
            status=200,
        )


class PrisonApiTestCase(BaseTestCase):
    """
    Tests related to basic HMPPS Auth and Prison API (i.e. NOMIS) usage.
    """

    def test_hmpps_auth_hostname_used(self):
        self.assertTrue(settings.HMPPS_AUTH_BASE_URL)
        self.assertNotEqual(settings.HMPPS_AUTH_BASE_URL, settings.HMPPS_PRISON_API_BASE_URL)
        self.assertEqual(
            nomis.Connector().hmpps_auth_token_url,
            urljoin(settings.HMPPS_AUTH_BASE_URL, '/oauth/token', trailing_slash=False)
        )

    def test_cannot_access_nomis_if_key_not_set(self):
        """
        Test that can_access_nomis returns False if any of the required keys is not set.
        """
        required_keys = (
            'HMPPS_CLIENT_ID',
            'HMPPS_CLIENT_SECRET',
            'HMPPS_AUTH_BASE_URL',
            'HMPPS_PRISON_API_BASE_URL',
        )
        for key in required_keys:
            with override_settings(**{key: ''}):
                self.assertFalse(nomis.can_access_nomis())

    def test_token_cached(self):
        """
        Test that the token is cached when making a Prison API (i.e. NOMIS) call.
        """
        self.assertEqual(
            django_cache.cache.get(nomis.Connector.TOKEN_CACHE_KEY),
            None,
        )

        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps, token='my-token')
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/some/path'),
                json={},
                status=200,
            )

            nomis.connector.get('/some/path')

        self.assertEqual(
            django_cache.cache.get(nomis.Connector.TOKEN_CACHE_KEY),
            'my-token',
        )

    def test_gets_token_from_cache(self):
        """
        Test that any cached token is used when making a Prison API (i.e. NOMIS) call.
        """
        django_cache.cache.set(
            nomis.Connector.TOKEN_CACHE_KEY,
            'some-token',
        )

        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/some/path'),
                json={},
                status=200,
            )

            nomis.connector.get('/some/path')

        self.assertEqual(
            django_cache.cache.get(nomis.Connector.TOKEN_CACHE_KEY),
            'some-token',
        )

    def test_retries_after_401_response(self):
        """
        Test that if a request returns 401, the logic invalidates the cached token
        and retries again to make sure it wasn't because of the cached token.
        This happens even when the caller passes in retries == 0.
        """
        django_cache.cache.set(
            nomis.Connector.TOKEN_CACHE_KEY,
            'invalid-token',
        )

        path = '/some/path'
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                build_prison_api_v1_url(path),
                status=401,
            )
            self._mock_successful_auth_request(rsps, token='my-token')
            rsps.add(
                responses.GET,
                build_prison_api_v1_url(path),
                json={},
                status=200,
            )

            with silence_logger('mtp'):
                nomis.connector.get(path, retries=0)

        self.assertEqual(
            django_cache.cache.get(nomis.Connector.TOKEN_CACHE_KEY),
            'my-token',
        )

    def test_doesnt_retry_more_than_once_after_401_response(self):
        """
        Test that if a request returns 401, the logic invalidates the cached token
        and retries again to make sure it wasn't because of the cached token
        but it doesn't invalidate the token again if the subsequent call is still in error.
        """
        django_cache.cache.set(
            nomis.Connector.TOKEN_CACHE_KEY,
            'invalid-token',
        )

        path = '/some/path'
        with responses.RequestsMock() as rsps:
            rsps.add(
                responses.GET,
                build_prison_api_v1_url(path),
                status=401,
            )
            self._mock_successful_auth_request(rsps, token='my-token')
            rsps.add(
                responses.GET,
                build_prison_api_v1_url(path),
                status=401,
            )

            with silence_logger('mtp'):
                with self.assertRaises(HTTPError):
                    nomis.connector.get(path, retries=0)
            self.assertEqual(len(rsps.calls), 3)

        self.assertEqual(
            django_cache.cache.get(nomis.Connector.TOKEN_CACHE_KEY),
            'my-token',
        )


class GetAccountBalancesTestCase(BaseTestCase):
    """
    Tests related to the get_account_balances function.
    """

    def test_call(self):
        """
        Test that the function connects to Prison API (i.e. NOMIS) and gets the expected data.
        """
        actual_balances = {
            'cash': 500,
            'savings': 0,
            'spends': 25,
        }
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/prison/BMI/offenders/A1471AE/accounts'),
                json=actual_balances,
                status=200,
            )

            balances = nomis.get_account_balances('BMI', 'A1471AE')

        self.assertEqual(balances, actual_balances)


class GetTransactionHistoryTestCase(BaseTestCase):
    """
    Tests related to the get_transaction_history function.
    """
    TRANSACTIONS_RESPONSE = {
        'transactions': [
            {
                'id': '204564839-3',
                'type': {
                    'code': 'c',
                    'desc': 'some description'
                },
                'description': 'Transfer In Regular from caseload PVR',
                'amount': 12345,
                'date': '2016-10-21',
            },
        ],
    }

    def test_date_converted_to_string(self):
        """
        Test that the the date param is converted to string and passed in as query param.
        """
        url = build_prison_api_v1_url('/prison/BMI/offenders/A1471AE/accounts/spends/transactions')
        from_date = datetime.date(year=2019, month=10, day=30)

        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                f'{url}?from_date=2019-10-30',
                json=self.TRANSACTIONS_RESPONSE,
                status=200,
            )

            transactions = nomis.get_transaction_history('BMI', 'A1471AE', 'spends', from_date)

        self.assertEqual(transactions, self.TRANSACTIONS_RESPONSE)

    def test_string_date_passed_through(self):
        """
        Test that the string date param is kept untouched when passed in as query param.
        """
        url = build_prison_api_v1_url('/prison/BMI/offenders/A1471AE/accounts/spends/transactions')
        from_date = '2019-09-09'

        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                f'{url}?from_date={from_date}',
                json=self.TRANSACTIONS_RESPONSE,
                status=200,
            )

            transactions = nomis.get_transaction_history('BMI', 'A1471AE', 'spends', from_date)

        self.assertEqual(transactions, self.TRANSACTIONS_RESPONSE)

    def test_date_of_invalid_type_ignored(self):
        """
        Test that if the date param of the function is not of type string or date,
        its value is ignored and not passed in as query param.
        """
        url = build_prison_api_v1_url('/prison/BMI/offenders/A1471AE/accounts/spends/transactions')
        from_date = 1

        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                url,
                match_querystring=True,
                json=self.TRANSACTIONS_RESPONSE,
                status=200,
            )

            transactions = nomis.get_transaction_history('BMI', 'A1471AE', 'spends', from_date)

        self.assertEqual(transactions, self.TRANSACTIONS_RESPONSE)


class CreateTransactionTestCase(BaseTestCase):
    """
    Tests related to the create_transaction function.
    """

    def test_call(self):
        """
        Test that the function connects to Prison API (i.e. NOMIS) and gets the expected data.
        """
        actual_transaction_data = {
            'id': '6179604-1',
        }
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.POST,
                build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions'),
                json=actual_transaction_data,
                status=200,
            )

            transactions = nomis.create_transaction('BWI', 'A1471AE', 1634, 'CL123212', 'Canteen Purchase', 'CANT')

            self.assertEqual(transactions, actual_transaction_data)

            self.assertEqual(
                json.loads(rsps.calls[-1].request.body.decode()),
                {
                    'type': 'CANT',
                    'description': 'Canteen Purchase',
                    'amount': 1634,
                    'client_transaction_id': 'CL123212',
                    'client_unique_ref': 'CL123212',
                },
            )

    def test_does_not_retry_an_ambiguous_post_failure(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        connection_reset = ConnectionError(ProtocolError('Connection aborted', ConnectionResetError()))
        for failure in (408, 500, 502, 503, 504, connection_reset):
            with self.subTest(failure=failure), responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
                django_cache.cache.delete(nomis.Connector.TOKEN_CACHE_KEY)
                self._mock_successful_auth_request(rsps)
                if isinstance(failure, ConnectionError):
                    rsps.add(responses.POST, url, body=failure)
                else:
                    rsps.add(responses.POST, url, status=failure)
                rsps.add(responses.POST, url, json={'id': '6179604-1'}, status=201)

                with self.assertRaises((HTTPError, ConnectionError)):
                    nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')

                self.assertEqual([call.request.url for call in rsps.calls].count(url), 1)

    def test_authentication_failure_is_classified_before_the_credit_post(self):
        with responses.RequestsMock() as rsps:
            rsps.add(responses.POST, nomis.connector.hmpps_auth_token_url, status=401)
            with self.assertRaises(nomis.CreditTransactionNotSent):
                nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')
            self.assertEqual(len(rsps.calls), 1)

    def test_connect_timeout_is_classified_as_unsent_and_is_not_retried(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(responses.POST, url, body=ConnectTimeout())
            with self.assertRaises(nomis.CreditTransactionNotSent):
                nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')
            self.assertEqual([call.request.url for call in rsps.calls].count(url), 1)

    def test_connection_refusal_and_dns_failure_are_classified_as_unsent(self):
        django_cache.cache.set(nomis.Connector.TOKEN_CACHE_KEY, 'test-token')
        for error in (ConnectionRefusedError(), socket.gaierror()):
            with self.subTest(error=error), requests.Session() as session, mock.patch(
                'urllib3.util.connection.create_connection', side_effect=error,
            ) as connect:
                session.trust_env = False
                with self.assertRaises(nomis.CreditTransactionNotSent):
                    nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender', session=session)
                connect.assert_called_once()

    def test_transport_that_can_retry_posts_is_rejected_before_it_sends(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        with requests.Session() as session, responses.RequestsMock() as rsps:
            session.mount(url, HTTPAdapter(max_retries=TransportRetry(total=1, allowed_methods=None)))
            with self.assertRaises(ImproperlyConfigured):
                nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender', session=session)
            self.assertEqual(len(rsps.calls), 0)

    def test_only_certificate_verification_failures_are_classified_as_unsent(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        for cause, expected in (
            (ssl.SSLCertVerificationError(), nomis.CreditTransactionNotSent),
            (ssl.SSLError(), SSLError),
        ):
            with self.subTest(cause=type(cause)), responses.RequestsMock() as rsps:
                django_cache.cache.delete(nomis.Connector.TOKEN_CACHE_KEY)
                self._mock_successful_auth_request(rsps)
                rsps.add(responses.POST, url, body=SSLError(MaxRetryError(None, url, TransportSSLError(cause))))
                with self.assertRaises(expected):
                    nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')
                self.assertEqual([call.request.url for call in rsps.calls].count(url), 1)

    def test_does_not_follow_a_redirect_that_would_replay_the_post(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(responses.POST, url, status=307, headers={'Location': f'{url}/other'})
            with self.assertRaises(HTTPError) as error:
                nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')
            self.assertEqual(error.exception.response.status_code, 307)
            self.assertEqual(rsps.calls[-1].request.url, url)

    def test_lookup_uses_the_original_reference_and_a_get(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions/123')
        transaction = {'id': '6179604-1', 'amount': 1634, 'type': {'code': 'MTDS'}}
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(responses.GET, url, json=transaction, status=200)
            self.assertEqual(nomis.get_transaction_by_client_unique_ref('BWI', 'A1471AE', 123), transaction)

    def test_unauthorized_credit_post_refreshes_authentication_for_lookup_only(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        transaction = {'id': '6179604-1', 'amount': 1634, 'type': {'code': 'MTDS'}}
        django_cache.cache.set(nomis.Connector.TOKEN_CACHE_KEY, 'old-token')
        with responses.RequestsMock() as rsps:
            rsps.add(responses.POST, url, status=401)
            self._mock_successful_auth_request(rsps, token='new-token')
            rsps.add(responses.GET, f'{url}/123', json=transaction, status=200)

            with self.assertRaises(HTTPError) as error:
                nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')

            self.assertEqual(error.exception.response.status_code, 401)
            self.assertEqual(nomis.get_transaction_by_client_unique_ref('BWI', 'A1471AE', 123), transaction)
            self.assertEqual([call.request.url for call in rsps.calls].count(url), 1)
            self.assertEqual(rsps.calls[-1].request.headers['Authorization'], 'Bearer new-token')

    def test_verified_invalid_token_is_classified_before_processing_without_retrying(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        django_cache.cache.set(nomis.Connector.TOKEN_CACHE_KEY, 'old-token')
        with responses.RequestsMock() as rsps:
            rsps.add(responses.POST, url, status=401, headers={
                'WWW-Authenticate': 'Bearer error="invalid_token", error_description="Token expired, refresh required"',
            })
            with self.assertRaises(nomis.CreditTransactionNotSent):
                nomis.create_credit_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender')

            self.assertEqual([call.request.url for call in rsps.calls], [url])
            self.assertIsNone(django_cache.cache.get(nomis.Connector.TOKEN_CACHE_KEY))

    def test_disbursement_still_uses_its_retry_budget(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        transaction = {'id': '6179604-1'}
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(responses.POST, url, status=503)
            rsps.add(responses.POST, url, json=transaction, status=201)
            response = nomis.create_transaction('BWI', 'A1471AE', 1634, 'd123', 'Sent to recipient', 'RELA', retries=1)
            self.assertEqual(response, transaction)

    def test_legacy_credit_call_keeps_its_retry_policy(self):
        url = build_prison_api_v1_url('/prison/BWI/offenders/A1471AE/transactions')
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(responses.POST, url, status=503)
            rsps.add(responses.POST, url, json={'id': '6179604-1'}, status=201)
            result = nomis.create_transaction('BWI', 'A1471AE', 1634, '123', 'Sent by sender', 'MTDS', retries=1)
            self.assertEqual(result, {'id': '6179604-1'})


class GetPhotographDataTestCase(BaseTestCase):
    """
    Tests related to the get_photograph_data function.
    """

    def test_call(self):
        """
        Test that the function connects to Prison API (i.e. NOMIS) and gets the expected data.
        """
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/offenders/A1471AE/image'),
                json={
                    'image': 'some-image',
                },
                status=200,
            )

            photo_data = nomis.get_photograph_data('A1471AE')

        self.assertEqual(photo_data, 'some-image')

    def test_returns_none_if_nomis_does_not_include_image(self):
        """
        Test that the function returns None if the Prison API (i.e. NOMIS) response doesn't include any image.
        """
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/offenders/A1471AE/image'),
                json={},
                status=200,
            )

            photo_data = nomis.get_photograph_data('A1471AE')

        self.assertEqual(photo_data, None)


class GetLocationTestCase(BaseTestCase):
    """
    Tests related to the get_location function.
    """

    def _test_get_location_scenario(self, nomis_mocked_response, expected_location_dict):
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/offenders/A1401AE/location'),
                json=nomis_mocked_response,
            )
            actual_location_dict = nomis.get_location('A1401AE')
        self.assertEqual(actual_location_dict, expected_location_dict)

    def test_housing_location_no_housing(self):
        """
        Test that if the Prison API (i.e. NOMIS) response doesn't include 'housing_location',
        the returned value doesn't include that either.
        """
        self._test_get_location_scenario(
            {
                'establishment': {
                    'code': 'BXI',
                    'desc': 'BRIXTON (HMP)'
                }
            },
            {'nomis_id': 'BXI', 'name': 'BRIXTON (HMP)'}
        )

    def test_housing_location_dict_housing(self):
        """
        Test that if the Prison API (i.e. NOMIS) response includes 'housing_location',
        the returned value includes that as well.
        """
        self._test_get_location_scenario(
            {
                'establishment': {
                    'code': 'BXI',
                    'desc': 'BRIXTON (HMP)'
                },
                'housing_location': {
                    'description': 'BXI-H-2-001',
                    'levels': [
                        {'type': 'Wing', 'value': 'H'},
                        {'type': 'Landing', 'value': '2'},
                        {'type': 'Cell', 'value': '001'},
                    ]
                }
            },
            {
                'nomis_id': 'BXI',
                'name': 'BRIXTON (HMP)',
                'housing_location': {
                    'description': 'BXI-H-2-001',
                    'levels': [
                        {'type': 'Wing', 'value': 'H'},
                        {'type': 'Landing', 'value': '2'},
                        {'type': 'Cell', 'value': '001'},
                    ]
                }
            }
        )

    def test_housing_location_absent_levels(self):
        """
        Test that if the Prison API (i.e. NOMIS) response doesn't include housing_location.levels,
        the returned value uses [] instead.
        """
        self._test_get_location_scenario(
            {
                'establishment': {'code': 'WWI', 'desc': 'WANDSWORTH (HMP)'},
                'housing_location': {
                    'description': 'WWI-COURT',
                }
            },
            {
                'nomis_id': 'WWI', 'name': 'WANDSWORTH (HMP)',
                'housing_location': {
                    'description': 'WWI-COURT',
                    'levels': [],
                }
            }
        )

    def test_housing_location_absent_description(self):
        """
        Test that if the Prison API (i.e. NOMIS) response doesn't include housing_location.description,
        the returned value uses the value from establishment.desc instead.
        """
        self._test_get_location_scenario(
            {
                'establishment': {'code': 'HEI', 'desc': 'HMP HEWELL'},
                'housing_location': {
                    'levels': [
                        {'type': 'Block', 'value': '1'},
                        {'type': 'Tier', 'value': '1'},
                        {'type': 'Spur', 'value': 'A'},
                        {'type': 'Cell', 'value': '001'},
                    ]
                }
            },
            {
                'nomis_id': 'HEI', 'name': 'HMP HEWELL',
                'housing_location': {
                    'description': 'HEI-1-1-A-001',
                    'levels': [
                        {'type': 'Block', 'value': '1'},
                        {'type': 'Tier', 'value': '1'},
                        {'type': 'Spur', 'value': 'A'},
                        {'type': 'Cell', 'value': '001'},
                    ]
                }
            }
        )

    def test_returns_none_if_nomis_does_not_include_establishment(self):
        """
        Test that the function returns None if the Prison API (i.e. NOMIS) response doesn't include any establishment.
        """
        with responses.RequestsMock() as rsps:
            self._mock_successful_auth_request(rsps)
            rsps.add(
                responses.GET,
                build_prison_api_v1_url('/offenders/A1401AE/location'),
                json={},
                status=200,
            )

            actual_location_dict = nomis.get_location('A1401AE')

        self.assertEqual(actual_location_dict, None)
