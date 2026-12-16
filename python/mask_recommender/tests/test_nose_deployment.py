import importlib.util
import io
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'deploy_nose_recommender', Path(__file__).resolve().parents[3] / 'scripts' / 'deploy_nose_recommender.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def result(ids, scores):
    return {'mask_id': dict(enumerate(ids)), 'proba_fit': dict(enumerate(scores))}


def test_reordering_identical_scores_does_not_pass_nose_sensitivity_check():
    with pytest.raises(RuntimeError, match='did not change scores'):
        deploy.score_change(result([1, 2], [.8, .4]), result([2, 1], [.4, .8]))


def test_changed_mask_scores_pass_independently_of_ranking_order():
    assert deploy.score_change(result([1, 2], [.8, .4]), result([2, 1], [.5, .7]))['compared_scores'] == 2


def test_lambda_training_failure_cannot_be_treated_as_success():
    response = {'FunctionError': 'Unhandled', 'Payload': io.BytesIO(json.dumps({'errorType': 'RuntimeError'}).encode())}
    with pytest.raises(RuntimeError, match='Lambda invocation failed'):
        deploy.decode_response(response)


def test_lambda_http_failure_cannot_be_treated_as_success():
    response = {'Payload': io.BytesIO(json.dumps({'statusCode': 500, 'body': '{}'}).encode())}
    with pytest.raises(RuntimeError, match='status 500'):
        deploy.decode_response(response)


def test_empty_staging_pointer_is_supported_but_access_denial_is_not_hidden():
    from unittest.mock import Mock
    from botocore.exceptions import ClientError
    s3 = Mock()
    s3.get_object.side_effect = ClientError({'Error': {'Code': 'NoSuchKey'}}, 'GetObject')
    assert deploy.read_pointer(s3, 'staging', 'pointer') is None
    s3.get_object.side_effect = ClientError({'Error': {'Code': 'AccessDenied'}}, 'GetObject')
    with pytest.raises(ClientError):
        deploy.read_pointer(s3, 'staging', 'pointer')


def test_staging_validation_flag_is_rejected_for_production(monkeypatch):
    import sys
    monkeypatch.setattr(sys, 'argv', ['deploy', '--environment', 'production',
                        '--image-uri', 'unused', '--record', 'unused',
                        '--production-data-for-staging'])
    with pytest.raises(SystemExit) as error:
        deploy.main()
    assert error.value.code == 2
