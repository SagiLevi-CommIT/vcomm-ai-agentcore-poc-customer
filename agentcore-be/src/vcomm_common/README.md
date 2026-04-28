# DI Common

`di-common` is a Python package that provides utilities for database access, Amazon S3 integration, Supervisely API interaction, and logging.

## Features

* Database Access: Simplified interface for connecting and querying databases.

* Amazon S3 Integration: Easy-to-use wrapper for interacting with AWS S3.

* Supervisely API Access: Utility functions for seamless interaction with the Supervisely platform.

* Logging: Structured logging setup for debugging and monitoring.

## Insallation

Clone the repository and install manually:

```
git clone https://git-codecommit.us-east-1.amazonaws.com/v1/repos/di-common
cd di-common
pip install -r requirements.txt
python setup.py install
```

To install the package in development mode, allowing modifications without reinstallation:

```
pip install -e .
```
To include dependencies:

```
pip install -e . -r requirements.txt
```

## Contributing

1. Fork the repository.
1. Create a new branch (git checkout -b feature-branch).
1. Commit your changes (git commit -m 'Add new feature').
1. Push to the branch (git push origin feature-branch).
1. Open a pull request.

## Author

Arik Voronov

