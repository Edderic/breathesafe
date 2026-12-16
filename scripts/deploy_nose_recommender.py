"""Deploy the combined Lambda, train latent_nose_v1, and verify its live behavior.

Run from the reviewed GitHub workflow with configured AWS credentials. A failure
restores the previous image and model pointer. The record contains no credentials
or participant data. Existing Lambda environment variables remain unchanged.
"""
import argparse
import json
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def decode_response(response):
    payload = json.loads(response['Payload'].read())
    if response.get('FunctionError'):
        raise RuntimeError('Lambda invocation failed: ' + str(payload.get('errorType')))
    if payload.get('statusCode') != 200:
        raise RuntimeError('Lambda returned status ' + str(payload.get('statusCode')))
    body = payload['body']
    return json.loads(body) if isinstance(body, str) else body


def score_change(first, second):
    def by_mask(result):
        return {str(result['mask_id'][key]): value for key, value in result['proba_fit'].items()}

    left, right = by_mask(first), by_mask(second)
    differences = [abs(float(value) - float(right[key])) for key, value in left.items() if key in right]
    if not differences or max(differences) <= 1e-7:
        raise RuntimeError('Nose changes did not change scores at fixed total perimeter')
    return {'compared_scores': len(differences), 'max_absolute_score_change': max(differences)}


def read_pointer(s3, bucket, key):
    try:
        return s3.get_object(Bucket=bucket, Key=key)['Body'].read()
    except ClientError as error:
        if error.response['Error']['Code'] in ('NoSuchKey', '404'):
            return None
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--environment', choices=['staging', 'production'], required=True)
    parser.add_argument('--image-uri', required=True)
    parser.add_argument('--record', type=Path, required=True)
    parser.add_argument('--production-data-for-staging', action='store_true',
                        help='Validate production training input while publishing only staging artifacts')
    args = parser.parse_args()
    if args.production_data_for_staging and args.environment != 'staging':
        parser.error('--production-data-for-staging requires --environment staging')
    bucket = 'breathesafe' if args.environment == 'production' else 'breathesafe-staging'
    function = 'mask-recommender-' + args.environment
    pointer_key = 'mask_recommender/models/custom_latest.json'
    client = boto3.client('lambda', config=Config(read_timeout=1000, retries={'max_attempts': 0}))
    s3 = boto3.client('s3', region_name='us-east-2' if args.environment == 'staging' else 'us-east-1')
    function_state = client.get_function(FunctionName=function)
    old_image = function_state['Code']['ResolvedImageUri']
    training_base_url = function_state['Configuration'].get('Environment', {}).get('Variables', {}).get(
        'BREATHESAFE_BASE_URL') or ('https://www.breathesafe.xyz' if args.environment == 'production'
                                  else 'https://staging.breathesafe.xyz')
    training_auth = {}
    if args.production_data_for_staging:
        variables = client.get_function_configuration(FunctionName='mask-recommender-production')[
            'Environment']['Variables']
        token = variables.get('MASK_RECOMMENDER_INTERNAL_API_TOKEN')
        if not token:
            raise RuntimeError('Production training API token is not configured')
        training_auth = {'internal_api_token': token}
        training_base_url = 'https://www.breathesafe.xyz'
    old_pointer = read_pointer(s3, bucket, pointer_key)
    record = {'environment': args.environment, 'function': function,
              'previous_image': old_image, 'previous_pointer': json.loads(old_pointer) if old_pointer else None,
              'new_image': args.image_uri, 'training_base_url': training_base_url, 'status': 'prepared'}

    def save():
        args.record.write_text(json.dumps(record, indent=2) + '\n')

    def update_image(image):
        client.update_function_code(FunctionName=function, ImageUri=image)
        client.get_waiter('function_updated_v2').wait(
            FunctionName=function, WaiterConfig={'Delay': 5, 'MaxAttempts': 180})

    def invoke(payload):
        return decode_response(client.invoke(FunctionName=function, InvocationType='RequestResponse',
                                             Payload=json.dumps(payload).encode()))

    save()
    try:
        update_image(args.image_uri)
        record['status'] = 'image_deployed'
        save()
        # Uses the function's existing service credentials; does not print them.
        invoke({'method': 'train', 'environment': args.environment,
                'base_url': training_base_url,
                'model_type': 'custom_lr', 'nose_model': 'latent_nose_v1',
                'epochs': 200, 'learning_rate': 0.01, 'retrain_with_full': True,
                'class_reweight': False, 'raise_on_error': True, **training_auth})
        pointer = json.loads(s3.get_object(Bucket=bucket, Key=pointer_key)['Body'].read())
        metadata = json.loads(s3.get_object(Bucket=bucket, Key=pointer['metadata_key'])['Body'].read())
        if metadata.get('nose_model') != 'latent_nose_v1':
            raise RuntimeError('Published model metadata does not identify latent_nose_v1')
        if metadata['timestamp'] == (record['previous_pointer'] or {}).get('timestamp'):
            raise RuntimeError('Training did not publish a new model')
        warmed = invoke({'method': 'warmup'})
        if warmed['model']['timestamp'] != metadata['timestamp']:
            raise RuntimeError('Inference did not load the new artifact')
        base = {'nose_mm': 45, 'chin_mm': 125, 'top_cheek_mm': 100, 'mid_cheek_mm': 95, 'strap_mm': 130}
        first = invoke({'method': 'infer', 'facial_measurements': base})
        second = invoke({'method': 'infer', 'facial_measurements': dict(base, nose_mm=55, chin_mm=115)})
        for result in (first, second):
            if result['model'].get('nose_model') != 'latent_nose_v1' or result['model']['timestamp'] != metadata['timestamp']:
                raise RuntimeError('Inference model does not match the new nose model')
        record.update(status='verified', new_pointer=pointer,
                      nose_model=metadata['nose_model'], **score_change(first, second))
        save()
        print(json.dumps({key: record[key] for key in ('status', 'environment', 'nose_model', 'compared_scores', 'max_absolute_score_change')}))
        print('Verified model timestamp: ' + metadata['timestamp'])
    except Exception:
        record['status'] = 'rolling_back'
        save()
        # Restore the pointer before loading the prior image, then refresh caches.
        if old_pointer is None:
            s3.delete_object(Bucket=bucket, Key=pointer_key)
        else:
            s3.put_object(Bucket=bucket, Key=pointer_key, Body=old_pointer, ContentType='application/json')
        update_image(old_image)
        if old_pointer is not None:
            invoke({'method': 'warmup'})
        record['status'] = 'rolled_back'
        save()
        raise


if __name__ == '__main__':
    main()
