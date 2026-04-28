import os
import supervisely as sly
import shutil


def get_or_create_project(project_dir):
    if os.path.isdir(project_dir):
        try:
            return sly.Project(project_dir, sly.OpenMode.READ)
        except RuntimeError as e:
            print(f"Warning: Project directory '{project_dir}' invalid: {e}")
            if "Project is empty" in str(e):
                print(f"Deleting empty project directory: {project_dir}")
                shutil.rmtree(project_dir)
            else:
                raise ValueError(f"Project directory '{project_dir}' invalid: {e}")
        except Exception as e:
            print(f"Unexpected error: {e}")

    return sly.Project(project_dir, sly.OpenMode.CREATE)


def get_team_and_workspace(supervisely_api, team_name, workspace_name):
    team = supervisely_api.team.get_info_by_name(team_name)
    if not team:
        raise ValueError(f"Team '{team_name}' not found.")

    workspace = supervisely_api.workspace.get_info_by_name(team.id, workspace_name)
    if not workspace:
        raise ValueError(f"Workspace '{workspace_name}' not found in team '{team_name}'.")

    return team, workspace
