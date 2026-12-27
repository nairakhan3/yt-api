import pytest

from app.exceptions import InvalidVideoUrl
from app.utils import get_video_id


@pytest.mark.parametrize(
    "value",
    [
        "BaW_jenozKc",
        "https://youtu.be/BaW_jenozKc",
        "https://youtu.be/BaW_jenozKc?si=tracking",
        "https://www.youtube.com/watch?v=BaW_jenozKc",
        "https://www.youtube.com/watch?v=BaW_jenozKc&list=PL123",
        "https://www.youtube.com/embed/BaW_jenozKc",
        "https://www.youtube.com/shorts/BaW_jenozKc",
        "https://m.youtube.com/watch?feature=share&v=BaW_jenozKc",
    ],
)
def test_get_video_id(value):
    assert get_video_id(value) == "BaW_jenozKc"


def test_get_video_id_rejects_invalid_input():
    with pytest.raises(InvalidVideoUrl):
        get_video_id("https://example.com/not-a-video")
