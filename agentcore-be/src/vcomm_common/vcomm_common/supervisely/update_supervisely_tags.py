import copy
import os
from tqdm import tqdm

import supervisely as sly

from vcomm_common.aws.utils import get_aws_secret
from vcomm_common.logger import setup_logger

"""
This script automates the process of updating tags in Supervisely projects and datasets.
Possible tag changes include:
- Adding new tags with possible values and colors.
- Removing existing tags.
- Setting tag values for all images in a dataset.

"""

class SuperviselyProjectUpdater:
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

    def update_metadata(self, project_name, project_id, tag_changes_config):
        # Get metadata from the remote project
        meta_json = self.api.project.get_meta(project_id)
        meta = sly.ProjectMeta.from_json(meta_json)

        # Add / remove tags in the project metadata
        updated_meta = copy.deepcopy(meta)
        if 'remove' in tag_changes_config:
            remove_config = tag_changes_config['remove']
            for tag_name in remove_config:
                if tag_name not in meta.tag_metas.keys():
                    self.logger.warning(f"Tag {tag_name} does not exist in the project metadata. Skipping...")
                    continue
                updated_meta = updated_meta.delete_tag_meta(tag_name)

        if 'add' in tag_changes_config:
            add_config = tag_changes_config['add']
            for tag_name, tag_config in add_config.items():
                if tag_name in meta.tag_metas.keys():
                    self.logger.warning(f"Tag {tag_name} already exists in the project metadata. Skipping...")
                    continue
                tag_values = tag_config['values']
                tag_color = tag_config['color']
                sly_tag = sly.TagMeta(tag_name, sly.TagValueType.ONEOF_STRING, possible_values=tag_values,
                                      color=tag_color)
                updated_meta = updated_meta.add_tag_meta(sly_tag)
        # Check if meta and updated_meta are the same
        if meta == updated_meta:
            update_required = False
        else:
            update_required = True

        # Set tag values in the project metadata if any changes were made
        if update_required:
            self.logger.info(f"Updating metadata in project: {project_name}")
            self.api.project.update_meta(project_id, updated_meta.to_json())
        else:
            self.logger.info(f"No metadata changes required in project: {project_name}")

        return updated_meta

    def update_dataset_tags(self, updated_meta, dataset, tag_changes_config):
        # Fetch images in the dataset
        dataset_images = self.api.image.get_list(dataset.id)
        dataset_images = sorted(dataset_images, key=lambda x: x.name)
        tags_changed = 0
        for img_info in tqdm(dataset_images, desc=f"Updating tags in dataset: {dataset.name}"):
            # Get existing annotation
            ann_info = self.api.annotation.download(img_info.id)
            ann_json = ann_info.annotation
            annotation = sly.Annotation.from_json(ann_json, updated_meta)
            current_tags = {tag.meta.name: tag for tag in annotation.img_tags}

            # Update tags based on the configuration
            if 'add' in tag_changes_config:
                add_config = tag_changes_config['add']
                for tag_name, tag_config in add_config.items():
                    if tag_name not in current_tags:
                        tag_values = tag_config['values']
                        current_tags[tag_name] = sly.Tag(updated_meta.get_tag_meta(tag_name), value=tag_values[0])
                        tags_changed += 1
            if 'set' in tag_changes_config:
                set_config = tag_changes_config['set']
                for tag_name, tag_value in set_config.items():
                    current_tags[tag_name] = sly.Tag(updated_meta.get_tag_meta(tag_name), value=tag_value)
                    tags_changed += 1

            # Update the supervisely annotation with the new tags
            updated_annotation = annotation.clone(img_tags=sly.TagCollection(current_tags.values()))
            self.api.annotation.upload_ann(img_info.id, updated_annotation)
        self.logger.info(f"Updated {tags_changed} tags in dataset: {dataset.name}")

    def run(self, tag_changes_config, whitelist_datasets=None):
        """
        tag_changes_config: {
            'remove': ['tag1', 'tag2'],
            'add': {'tag3': {'values': ['val1', 'val2'], 'color': [r, g, b]}}
            'set': {'tag4': 'val3'}
          }
        :return:
        """
        self.logger.info('Starting tag update on remote project...')
        project_name = str(self.client_name)

        team = self.api.team.get_info_by_name(self.team_name)
        workspace = self.api.workspace.get_info_by_name(team.id, self.workspace_name)
        project = self.api.project.get_info_by_name(workspace.id, project_name)

        if project is None:
            self.logger.error(f"Project {project_name} does not exist. Exiting...")
            return

        project_id = project.id

        # Update project metadata
        updated_meta = self.update_metadata(project_name, project_id, tag_changes_config)

        # Process project datasets
        datasets = self.api.dataset.get_list(project_id)
        if whitelist_datasets:
            datasets = [dataset for dataset in datasets if dataset.name in whitelist_datasets]
        self.logger.info(f"Updating {len(datasets)} datasets in project: {project_name}")
        datasets = sorted(datasets, key=lambda x: x.name)
        for dataset in datasets:
            self.update_dataset_tags(updated_meta, dataset, tag_changes_config)

        self.logger.info("Tag update complete.")


def update_supervisely_tags(project_base_dir, client_name, workspace_name, tag_changes_config, whitelist_datasets=None):
    uploader = SuperviselyProjectUpdater(project_base_dir=project_base_dir, client_name=client_name,
                                         workspace_name=workspace_name)
    uploader.run(tag_changes_config, whitelist_datasets=whitelist_datasets)


def example():
    workspace_name = 'defect_matching'
    client_name = 'coryell'
    project_base_dir = '/home/ubuntu/di-pavement/data/supervisely/projects_update'

    whitelist_datasets = [
        "Co Rd 113", "Co Rd 128", "Co Rd 137", "Co Rd 140",
        "Co Rd 195", "Co Rd 233", "Co Rd 238", "Co Rd 239",
        "Co Rd 339", "Prairie View Rd", "Cactus Ln", "Co Rd 107",
        "Co Rd 160", "Co Rd 162", "Co Rd 196", "Co Rd 245",
        "Co Rd 265", "Co Rd 269", "Co Rd 341", "Horse Shoe Bend",
        "Lutheran Church Rd", "Snow Rd", "Twin Hills Rd", "Co Rd 139",
        "Co Rd 176", "Co Rd 226", "Co Rd 247", "Co Rd 249",
        "Co Rd 356", "Ft Panic Rd", "Greenbriar Rd",
        "Slater Rd", 'Harmon Rd'
    ]

    tag_changes_config = {
        'add':
            {
                'Road Type': {
                    'values': ['Paved', 'Gravel', 'Mixed', 'Other'],
                    'color': [200, 160, 60]
                },
            },
    }

    update_supervisely_tags(project_base_dir, client_name, workspace_name, tag_changes_config,
                            whitelist_datasets=whitelist_datasets)


if __name__ == '__main__':
    example()
