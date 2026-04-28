import os
import json
import shutil

import supervisely as sly
from tqdm import tqdm

from vcomm_common.supervisely.supervisely_utils import get_or_create_project, get_team_and_workspace
from vcomm_common.aws.utils import get_aws_secret
from vcomm_common.logger import setup_logger

"""
This script automates the process of downloading image datasets and their corresponding annotations from Supervisely.

- Connects to the Supervisely server using API token and address.
- Downloads a specified project from a given team and workspace.
- Optionally filters datasets to download using a whitelist.
- Checks if the dataset's directory already exists locally; skips downloading if it does.
- Downloads images and their corresponding annotations (in JSON format) from the project.

"""


class SuperviselyProjectDownloader:
    AWS_SECRETS_MANAGER_PARAMS = {
        'secret_name': 'research/supervisely_api',
        'region_name': 'us-east-1',
    }

    def __init__(self, project_base_dir, client_name, workspace_name, team_name='IndiVillage'):
        self.logger = setup_logger(self.__class__.__name__)
        self.client_name = client_name
        self.project_dir = os.path.join(project_base_dir, self.client_name)
        self.workspace_name = workspace_name
        self.team_name = team_name

        self.supervisely_secret = get_aws_secret(**self.AWS_SECRETS_MANAGER_PARAMS)
        self.supervisely_token = self.supervisely_secret['SUPERVISELY_API_TOKEN']
        self.address = self.supervisely_secret['SUPERVISELY_SERVER_ADDRESS']
        self.api = sly.Api(self.address, self.supervisely_token)

    @staticmethod
    def _filter_datasets(datasets_info, whitelist_datasets):
        if whitelist_datasets:
            return [ds for ds in datasets_info if ds.name in whitelist_datasets]
        return datasets_info

    def _download_images(self, dataset_info, dest_dataset):
        image_infos = self.api.image.get_list(dataset_info.id)
        if not image_infos:
            self.logger.info(f"No images found in dataset '{dataset_info.name}'.")
            return

        img_ids, img_names = zip(*[(img.id, img.name) for img in image_infos])
        img_paths = [os.path.join(dest_dataset.img_dir, name) for name in img_names]

        self.logger.info(f"Downloading {len(image_infos)} images for dataset '{dataset_info.name}'")
        with tqdm(total=len(image_infos), desc=f"Downloading images [{dataset_info.name}]") as pbar:
            self.api.image.download_paths(dataset_info.id, list(img_ids), img_paths,
                                          progress_cb=lambda *args: pbar.update(1))
        self.logger.info(f"Finished downloading images for {dataset_info.name}")

    def _download_annotations(self, dataset_info, dest_dataset):
        annotation_infos = self.api.annotation.get_list(dataset_info.id)
        if not annotation_infos:
            self.logger.info(f"No annotations found in dataset '{dataset_info.name}'.")
            return

        ann_image_names = [ann_info.image_name for ann_info in annotation_infos]
        ann_image_ids = [ann_info.image_id for ann_info in annotation_infos]

        self.logger.info(f"Downloading annotations for dataset '{dataset_info.name}'")
        with tqdm(total=len(ann_image_ids), desc=f"Downloading annotations [{dataset_info.name}]") as pbar:
            annotations = self.api.annotation.download_json_batch(dataset_info.id, ann_image_ids,
                                                                  progress_cb=lambda *args: pbar.update(1))

        if len(annotations)!= len(ann_image_names):
            raise ValueError("Downloaded annotations of different length than image names list")

        ann_paths = []
        for image_file_name in ann_image_names:
            image_name = os.path.splitext(image_file_name)[0]
            ann_path = os.path.join(dest_dataset.ann_dir, f"{image_name}.json")
            ann_paths.append(ann_path)

        for ann, ann_path in zip(annotations, ann_paths):
            with open(ann_path, 'w', encoding='utf8') as f:
                json.dump(ann, f, indent=4)
        self.logger.info(f"Finished downloading annotations for {dataset_info.name}")

    def download_dataset(self, dataset_info, dest_project, delete_existing, annotations_only):
        dataset_name = dataset_info.name
        dest_dataset_dir = os.path.join(self.project_dir, dataset_name)

        if os.path.exists(dest_dataset_dir):
            if delete_existing:
                self.logger.info(f"DELETING: Dataset '{dataset_name}' already exists.")
                shutil.rmtree(dest_dataset_dir)
                dest_project = sly.Project(self.project_dir, sly.OpenMode.READ)
            else:
                self.logger.info(f"SKIPPING: Dataset '{dataset_name}' already exists.")
                return

        self.logger.info(f'Creating destination dataset: {dataset_name}')
        dest_dataset = dest_project.create_dataset(dataset_name)

        self._download_annotations(dataset_info, dest_dataset)
        if not annotations_only:
            self._download_images(dataset_info, dest_dataset)
        self.logger.info(f"Dataset '{dataset_name}' downloaded successfully")

    def download_project(self, whitelist_datasets=None, delete_existing=False, annotations_only=False):
        self.logger.info('Starting to download project from remote...')
        team, workspace = get_team_and_workspace(self.api, self.team_name, self.workspace_name)

        project_name = str(self.client_name)
        project = self.api.project.get_info_by_name(workspace.id, project_name)
        if not project:
            raise ValueError(f"Project '{project_name}' not found in workspace '{self.workspace_name}'.")

        dest_project = get_or_create_project(self.project_dir)

        datasets_info = self.api.dataset.get_list(project.id)
        datasets_info = self._filter_datasets(datasets_info, whitelist_datasets)

        if not datasets_info:
            self.logger.info("No datasets found to download.")
            return

        # Sort datasets by name
        datasets_info = sorted(datasets_info, key=lambda x: x.name)
        self.logger.info(f"Downloading datasets: {[ds.name for ds in datasets_info]}")
        for dataset_info in datasets_info:
            self.download_dataset(dataset_info, dest_project, delete_existing, annotations_only)

        self.logger.info(f"Project '{self.client_name}' downloaded successfully to '{self.project_dir}'.")


def download_project(project_base_dir, client_name, workspace_name, team_name='IndiVillage',
                     whitelist_datasets=None, delete_existing=False, annotations_only=False):
    downloader = SuperviselyProjectDownloader(project_base_dir=project_base_dir, client_name=client_name,
                                              workspace_name=workspace_name, team_name=team_name,
                                              )
    downloader.download_project(whitelist_datasets=whitelist_datasets, delete_existing=delete_existing,
                                annotations_only=annotations_only)


def example():
    client_name = 'NJT'
    project_dir = './data/supervisely/downloaded'
    workspace_name = 'defect_matching'
    annotations_only = True
    download_project(project_base_dir=project_dir,
                     client_name=client_name,
                     workspace_name=workspace_name,
                     annotations_only=annotations_only)


# Example usage:
if __name__ == "__main__":
    example()
