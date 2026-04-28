import boto3

from vcomm_common.logger import setup_logger


class BatchApi:
    def __init__(self, job_queue, job_definition, script_path, aws_region='us-east-1'):
        self.logger = setup_logger(self.__class__.__name__)
        self.job_queue = job_queue
        self.job_definition = job_definition
        self.script_path = script_path
        self.aws_region = aws_region

        self.batch_client = boto3.client('batch', region_name=self.aws_region)

    @staticmethod
    def _generate_command(script_path, params):
        # Start with running the script with python3
        cmd = ['python3', script_path]
        for key, value in params.items():
            if value is None: # Special case for store_true type
                cmd.append(key)
            else:
                cmd.append(key)
                cmd.append(str(value))
        return cmd

    def run_jobs(self, job_records):
        self.logger.info(f"Starting to submit jobs to AWS Batch: {len(job_records)} jobs.")
        for record in job_records:
            job_name = record['name']
            params = record['params']
            self.logger.info(f"Preparing to submit job: {job_name}")
            try:
                cmd = self._generate_command(self.script_path, params)
                response = self.batch_client.submit_job(
                    jobName=job_name,
                    jobQueue=self.job_queue,
                    jobDefinition=self.job_definition,
                    containerOverrides={'command': cmd}
                )
                self.logger.info(f"Job {job_name} submitted successfully.")
                self.logger.debug(f"Job submission response: {response}")
            except Exception as e:
                self.logger.error(f"Failed to submit job {job_name}. Error: {e}")
            else:
                self.logger.info(f"Job {job_name} command sent:\n{' '.join(cmd)}")

        self.logger.info(f"All jobs processed for submission.")


def example():
    """
    This job runs object detection training jobs with different classes on AWS Batch.
    """

    job_records = [
        {
            'name': 'Corrosion',
            'params': {
                '--config-file': '/home/appuser/detectron2/projects/ViTDet/configs/COCO/cascade_mask_rcnn_vitdet_b_100ep.py',
                'CLASS_NAMES': ['Corrosion'],
                'eval_period': '2000',
                'rel_area_thr': '0.005',
                'merge': 'False',
                'checkpoint': 'model_final_435fa9.pkl',
                'seed': '42'
            }
        },
        {
            'name': 'Spall',
            'params': {
                '--config-file': '/home/appuser/detectron2/projects/ViTDet/configs/COCO/cascade_mask_rcnn_vitdet_b_200ep.py',
                'CLASS_NAMES': ['Spall'],
                'eval_period': '3000',
                'rel_area_thr': '0.006',
                'merge': 'True',
                'checkpoint': 'model_final_abc123.pkl',
                'seed': '99'
            }
        }
    ]

    job_submitter = BatchApi(
        job_queue='training_queue_large_new_g5',
        job_definition='training_job_definition_new_g5',
        script_path='training/lazyconfig_train_net.py'
    )

    job_submitter.run_jobs(job_records)


if __name__ == "__main__":
    example()
