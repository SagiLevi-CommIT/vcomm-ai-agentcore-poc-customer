import os
import shutil
import glob
import json

from PIL import Image, ImageOps
import tqdm
import supervisely as sly

from vcomm_common.supervisely.supervisely_utils import get_or_create_project, get_team_and_workspace
from vcomm_common.aws.utils import get_aws_secret
from vcomm_common.logger import setup_logger

"""
This script automates the process of uploading image datasets and their corresponding annotations to Supervisely.

- Creates a local project from the provided source directory, including copying images and creating empty annotations.
- Uploads the local project to a remote Supervisely workspace.
- Allows the assignment of predefined tags (e.g., 'Image Similarity', 'Label Similarity') to images during the upload.
- Handles the creation of datasets, image uploads, and metadata for each dataset.
- Supports the addition of tags and annotations for each image in the project.

"""


class SuperviselyUploader:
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
    def get_corrected_image_size(image_path):
        with Image.open(image_path) as img:
            # Apply EXIF orientation if present
            img = ImageOps.exif_transpose(img)
            width, height = img.size
            return width, height

    def create_local_dataset(self, source_dir, project, local_dataset_name):
        self.logger.info(f'Creating local dataset {local_dataset_name}')
        dataset = project.create_dataset(local_dataset_name)
        img_dir = dataset.img_dir

        # Copy images
        source_folder = os.path.join(source_dir, local_dataset_name)
        image_extensions = ('*.png', '*.jpg', '*.jpeg', '*.bmp', '*.gif')
        self.logger.info(f'Copying images from {os.path.join(source_dir, local_dataset_name)}')
        source_image_paths = []
        for ext in image_extensions:
            for source_image_path in glob.glob(os.path.join(source_folder, '**', ext), recursive=True):
                source_image_paths.append(source_image_path)

        for source_image_path in tqdm.tqdm(source_image_paths, desc=f'Copying images for {local_dataset_name}'):
            shutil.copy(source_image_path, img_dir)

        # Create empty annotations
        target_image_paths = glob.glob(os.path.join(img_dir, '*.*'))
        for image_path in tqdm.tqdm(target_image_paths, desc=f'Creating empty annotations for {local_dataset_name}'):
            image_width, image_height = self.get_corrected_image_size(image_path)
            annotation = {
                "description": "",
                "tags": [],
                "size": {
                    "height": image_height,
                    "width": image_width,
                },
                "objects": []
            }
            json_path = image_path.replace('/img/', '/ann/') + '.json'
            with open(json_path, 'w', encoding='utf8') as json_file:
                json.dump(annotation, json_file, ensure_ascii=False)

    def upload_project_to_remote(self, project_dir, client_name, tag_dict, whitelist_datasets):
        if not os.path.isdir(project_dir):
            raise NotADirectoryError(f"Project directory '{project_dir}' not found.")
        self.logger.info('Uploading local project to remote Supervisely workspace')

        team, workspace = get_team_and_workspace(self.api, self.team_name, self.workspace_name)

        project_fs = sly.Project(project_dir, sly.OpenMode.READ)

        project = self.api.project.get_info_by_name(workspace.id, client_name)
        if not project:
            project = self.api.project.create(workspace.id, client_name, description=client_name,
                                              change_name_if_conflict=True)
        self._upload_metadata(project, tag_dict)

        self._upload_datasets(project, project_fs, tag_dict, whitelist_datasets)

    def _upload_metadata(self, project, tag_dict):
        """

        Uploads metadata to the Supervisely project, including tag definitions.

        Note:
        This method has been tested and does NOT affect already existing labels in the project,
        because tags are only updated if they do not already exist.
        """
        self.logger.info('Uploading metadata')
        tag_metas = [
            sly.TagMeta(tag_name, sly.TagValueType.ONEOF_STRING, possible_values=options['values'],
                        applicable_to=sly.TagApplicableTo.IMAGES_ONLY, color=options.get('color', None))
            for tag_name, options in tag_dict.items()
        ]
        meta = sly.ProjectMeta.from_json(self.api.project.get_meta(project.id))
        for tag_meta in tag_metas:
            if tag_meta.name not in meta.tag_metas.keys():
                meta = meta.add_tag_meta(tag_meta)
            else:
                self.logger.warning(f'Tag {tag_meta.name} already exists in project metadata. Skipping...')
        self.api.project.update_meta(project.id, meta.to_json())

    def _upload_datasets(self, project, project_fs, tag_dict, whitelist_datasets):
        uploaded_datasets_count = 0
        uploaded_images_count = 0
        for dataset_fs in project_fs:
            dataset_name = dataset_fs.name
            # Skip if dataset is not in whitelist
            if (whitelist_datasets is not None) and (dataset_name not in whitelist_datasets):
                continue
            # Skip if dataset already exists
            dataset = self.api.dataset.get_info_by_name(project.id, dataset_name)
            if dataset:
                self.logger.info(f'SKIPPING: Dataset {dataset_name} already exists')
                continue
            dataset = self.api.dataset.create(project.id, dataset_name)
            self.logger.info(f'Uploading dataset {dataset_name}')

            names, img_paths, ann_paths = zip(
                *[(item_name, *dataset_fs.get_item_paths(item_name)) for item_name in dataset_fs]
            )
            img_infos = self.api.image.upload_paths(dataset.id, names, img_paths)
            self._upload_annotations(project.id, img_infos, img_paths, tag_dict)
            uploaded_images_count += len(img_infos)
            uploaded_datasets_count += 1
        self.logger.info(f'Uploaded {uploaded_datasets_count} datasets')
        self.logger.info(f'Uploaded {uploaded_images_count} images')

    def _upload_annotations(self, project_id, img_infos, img_paths, tag_dict):
        image_ids = [img_info.id for img_info in img_infos]
        tag_list = self.api.image.tag.get_list(project_id)

        ann_paths = []
        for img_path, image_id in zip(img_paths, image_ids):
            ann_path = img_path.replace('/img/', '/ann/') + '.json'
            with open(ann_path, 'r') as file:
                ann = json.load(file)
                ann['tags'] = []
                for tag in tag_list:
                    tag_name = tag.name
                    # Default to first value in tag dict or image tags data
                    tag_default_value = tag_dict[tag_name]['values'][0] if tag_name in tag_dict else \
                        tag.settings['values'][0]
                    ann['tags'].append({
                        'id': image_id,
                        'tagId': tag.id,
                        'name': tag_name,
                        'value': tag_default_value,
                    })
            with open(ann_path, 'w') as file:
                json.dump(ann, file, indent=4)
            ann_paths.append(ann_path)

        self.api.annotation.upload_paths(image_ids, ann_paths)

    def create_local_project(self, source_dir, whitelist_datasets):
        self.logger.info(f'Creating local project in {self.project_dir}')
        project = get_or_create_project(self.project_dir)
        for local_dataset_name in sorted(os.listdir(source_dir)):
            # Skip if dataset is not in whitelist
            if (whitelist_datasets is not None) and (local_dataset_name not in whitelist_datasets):
                continue

            # Create local dataset if it doesn't exist
            if local_dataset_name not in project.datasets.keys():
                local_dataset_dir = os.path.join(source_dir, local_dataset_name)
                if not os.path.isdir(local_dataset_dir):
                    continue
                self.create_local_dataset(source_dir, project, local_dataset_name)
            else:
                self.logger.info(f'SKIPPING: Dataset {local_dataset_name} already exists')
        self.logger.info('Local project created')

    def upload(self, tag_definitions, source_dir, whitelist_datasets=None):
        self.create_local_project(source_dir, whitelist_datasets)
        self.upload_project_to_remote(self.project_dir, self.client_name, tag_definitions, whitelist_datasets)
        self.logger.info('Upload complete')


def upload_project(project_base_dir, client_name, workspace_name, source_dir, tag_definitions, team_name='IndiVillage',
                   whitelist_datasets=None):
    uploader = SuperviselyUploader(project_base_dir=project_base_dir, client_name=client_name,
                                   workspace_name=workspace_name,
                                   team_name=team_name)
    uploader.upload(tag_definitions=tag_definitions, source_dir=source_dir, whitelist_datasets=whitelist_datasets)


def example():
    tag_definitions = {
        'Image Similarity': {
            'values': ['No Match', 'Match'],
            'color': [0, 238, 196],
        }
        ,
        'Label Similarity': {
            'values': ['No Match', 'Match'],
            'color': [255, 3, 214],
        },
    }
    workspace_name = 'defect_matching'
    project_base_dir = '/home/ubuntu/di-similarity-mast3r/data/supervisely/projects'
    source_dir = '/home/ubuntu/di-similarity-mast3r/data/visualizations/for_tagging/NJT'
    client_name = 'NJT'
    upload_project(project_base_dir=project_base_dir, client_name=client_name, workspace_name=workspace_name,
                   source_dir=source_dir, tag_definitions=tag_definitions)


if __name__ == "__main__":
    example()
