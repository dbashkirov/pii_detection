import pytest
from huggingface_hub import snapshot_download


@pytest.fixture(scope="session")
def model_path():
    return snapshot_download(
        "alrosait/spacy_ru_core_news_lg_pii",
        revision="6e8910613a7f58d4c57048dd0d39ab4994c1fb3c",
    )


@pytest.fixture(scope="session")
def benchmark_path():
    return snapshot_download(
        "hivetrace/pii-bench",
        repo_type="dataset",
        revision="17ab17139f0e1fcc80870bde1d491029a23ec521",
        allow_patterns="data/*.parquet",
    )
