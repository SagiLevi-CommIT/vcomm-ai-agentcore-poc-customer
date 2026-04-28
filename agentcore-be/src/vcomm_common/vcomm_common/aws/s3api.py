import os
import json
import mimetypes
import boto3
from tqdm import tqdm
from multiprocessing.pool import ThreadPool

from vcomm_common.logger import setup_logger


class S3Api:
    def __init__(self, bucket_name, region_name='us-east-1'):
        self.logger = setup_logger(self.__class__.__name__)
        self.s3_client = boto3.client('s3', region_name=region_name)
        self.s3_resource = boto3.resource('s3', region_name=region_name)
        self.bucket_name = bucket_name
        self.logger.info(f'Initialized S3 API\nRegion: {region_name}\nBucket: {bucket_name}')

    def download_file_from_s3(self, source_s3_key, target_local_path, pbar=None, skip_existing=True):
        if skip_existing and os.path.exists(target_local_path):
            self.logger.debug(f'File {target_local_path} already exists, skipping')
            if pbar:
                pbar.update(1)
            return
        os.makedirs(os.path.dirname(target_local_path), exist_ok=True)
        try:
            self.s3_client.download_file(self.bucket_name, source_s3_key, target_local_path)
        except Exception as e:
            self.logger.debug(f"Error downloading {self.bucket_name}-{source_s3_key}")
        if pbar:
            pbar.update(1)

    def download_files_from_s3_parallel(self, download_jobs, process_count=10):
        """
        Download files from S3 in parallel
        download_jobs is a list of tuples [s3_key (source), local_path (target)]
        """
        with tqdm(total=len(download_jobs), desc="Downloading Files", unit="file") as pbar:
            with ThreadPool(processes=process_count) as pool:
                jobs_with_pbar = [(s3_key, local_path, pbar) for s3_key, local_path in download_jobs]
                pool.starmap(self.download_file_from_s3, jobs_with_pbar)

    def download_directory_from_s3(self, source_s3_prefix, target_local_dir_path):
        self.logger.info(f'Downloading directory {source_s3_prefix} to {target_local_dir_path}')
        s3_keys = self.list_items_in_dir(source_s3_prefix)
        download_objs = []
        for s3_key in s3_keys:
            rel_path = s3_key.replace(source_s3_prefix, '')
            if rel_path.startswith('/'):
                rel_path = rel_path[1:]
            local_path = os.path.join(target_local_dir_path, rel_path)
            download_objs.append((s3_key, local_path))
        self.download_files_from_s3_parallel(download_objs)

    def upload_file_to_s3(self, source_local_path, target_s3_key, pbar=None, skip_existing=True):
        if skip_existing:
            # Check if file exists on S3
            try:
                self.s3_client.head_object(Bucket=self.bucket_name, Key=target_s3_key)
                self.logger.debug(f'File {target_s3_key} already exists on S3, skipping')
                if pbar:
                    pbar.update(1)
                return
            except Exception as e:
                self.logger.debug(f'File {target_s3_key} does not exist on S3, uploading')
        content_type = mimetypes.guess_type(source_local_path)[0] or 'text/plain'
        self.s3_client.upload_file(Filename=source_local_path,
                                   Bucket=self.bucket_name,
                                   Key=target_s3_key,
                                   ExtraArgs={
                                       'ContentType': content_type
                                   })
        if pbar:
            pbar.update(1)

    def upload_files_to_s3_parallel(self, upload_jobs, process_count=10):
        """
        Upload files to S3 in parallel
        upload_jobs is a list of tuples (source_local_path, target_s3_key)
        """
        with tqdm(total=len(upload_jobs), desc="Uploading Files", unit="file") as pbar:
            with ThreadPool(processes=process_count) as pool:
                jobs_with_pbar = [(source_local_path, target_s3_key, pbar) for source_local_path, target_s3_key in
                                  upload_jobs]
                pool.starmap(self.upload_file_to_s3, jobs_with_pbar)

    def upload_directory_to_s3(self, source_local_dir, target_s3_prefix):
        self.logger.info(f'Uploading directory {source_local_dir} to S3 prefix {target_s3_prefix}')

        source_local_dir = os.path.abspath(source_local_dir)
        if not os.path.isdir(source_local_dir):
            raise NotADirectoryError(f'Source local directory {source_local_dir} does not exist or is not a directory')

        if target_s3_prefix and not target_s3_prefix.endswith('/'):
            target_s3_prefix += '/'

        local_files = []
        for root, _, files in os.walk(source_local_dir):
            for local_file_path in files:
                local_files.append(os.path.join(root, local_file_path))

        upload_jobs = []
        for local_file_path in local_files:
            s3_key = target_s3_prefix + local_file_path.replace(source_local_dir, '').lstrip('/')
            upload_jobs.append((local_file_path, s3_key))
        self.upload_files_to_s3_parallel(upload_jobs)

    def get_latest_subfolder_name(self, prefix):
        res = []
        prefix = prefix if prefix.endswith('/') else prefix + '/'
        self.logger.info(f'Fetching latest subfolder in {prefix}')
        result = self.s3_client.list_objects_v2(Bucket=self.bucket_name, Prefix=prefix, Delimiter='/')
        if not result or 'CommonPrefixes' not in result:
            raise Exception(f"No files found in {self.bucket_name}/{prefix}")

        for o in result.get('CommonPrefixes', []):
            res.append(o.get('Prefix').replace(prefix, '')[:-1])
        latest_subfolder = sorted(res)[-1]
        self.logger.info(f'Latest subfolder: {latest_subfolder}')
        return latest_subfolder

    def get_latest_file_name(self, prefix):
        self.logger.info(f'Fetching latest file from {prefix}')
        object_listing = self.s3_client.list_objects_v2(Bucket=self.bucket_name, Prefix=prefix).get('Contents', [])
        if not object_listing:
            raise Exception(f"No files found in {self.bucket_name}/{prefix}")
        latest_file = sorted([x['Key'] for x in object_listing], reverse=True)[0]
        self.logger.info(f'Latest file: {latest_file}')
        return latest_file

    def stream_json(self, key):
        self.logger.info(f'Streaming JSON from {key}')
        content_object = self.s3_resource.Object(self.bucket_name, key)
        file_content = content_object.get()['Body'].read().decode('utf-8')
        json_content = json.loads(file_content)
        return json_content

    def list_items_in_dir(self, prefix):
        self.logger.info(f'Listing items in directory {prefix}')
        items = []
        continuation_token = None
        while True:
            params = {
                'Bucket': self.bucket_name,
                'Prefix': prefix,
            }
            if continuation_token:
                params['ContinuationToken'] = continuation_token
            result = self.s3_client.list_objects_v2(**params)
            if 'Contents' in result:
                items.extend([obj['Key'] for obj in result['Contents']])
            if 'NextContinuationToken' in result:
                continuation_token = result['NextContinuationToken']
            else:
                break
        self.logger.info(f'Found {len(items)} items in {prefix}')
        return items

    def list_subdirs(self, prefix):
        result = self.s3_client.list_objects_v2(Bucket=self.bucket_name, Prefix=prefix, Delimiter='/')
        subdirs = [content.get('Prefix') for content in result.get('CommonPrefixes', [])]
        self.logger.info(f'Found {len(subdirs)} subdirectories in {prefix}')
        return subdirs


if __name__ == '__main__':
    # Usage example - download images from test asset then re-upload them to a new prefix
    s3_api = S3Api('di.limbo')
    local_dir = './local_images'
    s3_prefix = 'Projects/client_test/asset_test/images_no_dup/'
    s3_api.download_directory_from_s3(s3_prefix, local_dir)
    upload_s3_prefix = 'Projects/client_test/asset_test_upload/images_no_dup/'
    s3_api.upload_directory_to_s3(local_dir, upload_s3_prefix)
