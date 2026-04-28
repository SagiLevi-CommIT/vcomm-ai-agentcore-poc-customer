from setuptools import setup, find_packages

def parse_requirements(filename):
    with open(filename) as f:
        lines = f.readlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith('#')]
# Code commit url https://git-codecommit.us-east-1.amazonaws.com/v1/repos/di-common
setup(
    name="vcomm_common",
    version="0.1",
    packages=find_packages(),
    install_requires=parse_requirements('requirements.txt'),
    author='Arik Voronov',
    description='Description of your package',
    url='https://git-codecommit.us-east-1.amazonaws.com/v1/repos/di-common',
    classifiers=[
        'Programming Language :: Python :: 3',
        'License :: OSI Approved :: MIT License',
        'Operating System :: OS Independent',
    ],
    python_requires='>=3.8',
    include_package_data=True,
    # package_data={
    #     'di_research_severity': ['configs/*.yaml', 'prompts/*.yaml'],  # For non-recursive inclusion
    # },
)