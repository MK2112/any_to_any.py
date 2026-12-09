import os
import pytest
from pathlib import Path
from core.controller import Controller
from utils.category import Category


from unittest.mock import MagicMock


@pytest.fixture
def controller():
    c = Controller()
    # Avoiding real ffmpeg calls on empty files
    c.audio_converter.to_audio = MagicMock()
    c.movie_converter.to_movie = MagicMock()
    c.movie_converter.to_codec = MagicMock()
    return c


def test_path_with_spaces_reconstruction(controller, tmp_path):
    # Testing logic in Controller.run; reconstructs paths from list of args
    # logic treats first arg as starting point.
    # Subsequent args are joined to previous if concatenated path exists.
    spaced_dir_name = "folder with spaces"
    spaced_dir = tmp_path / spaced_dir_name
    spaced_dir.mkdir()
    (spaced_dir / "test.mp3").touch()

    # Absolute path to ensure os.path.exists works as expected
    parts = str(spaced_dir).split()  # e.g. ["/tmp/folder", "with", "spaces"]
    # input_paths = [parts[0]] -> "/tmp/folder" (doesn't exist)
    # arg = "with" -> joined = "/tmp/folder with" (doesn't exist)
    # logic goes to 'else' -> input_paths[-1] = "/tmp/folder with"
    # next arg = "spaces" -> joined = "/tmp/folder with spaces" (EXISTS!)
    # logic goes to 'elif os.path.exists(joined) and not os.path.exists(previous)'
    # where previous is "/tmp/folder with"
    out_dir = tmp_path / "out"
    controller.run(
        input_path_args=parts,
        format="wav",
        output=str(out_dir),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )

    # Directory with spaces should be correctly reconstructed
    assert controller.audio_converter.to_audio.called
    assert os.path.exists(str(out_dir))


def test_two_relative_existing_paths_stay_separate(controller, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name, media in (("a", "one.mp3"), ("b", "two.mp3")):
        (tmp_path / name).mkdir()
        (tmp_path / name / media).touch()

    controller.run(
        input_path_args=["a", "b"],
        format="wav",
        output=str(tmp_path / "out"),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )

    assert controller.audio_converter.to_audio.call_count == 2


def test_recursive_path_scanning(controller, tmp_path):
    deep_dir = tmp_path / "a" / "b" / "c"
    deep_dir.mkdir(parents=True)
    (deep_dir / "file1.mp3").touch()
    (tmp_path / "file2.wav").touch()
    file_paths = {cat: [] for cat in controller._supported_formats}
    # Recursive logic used in Controller.run
    for root, _, files in os.walk(str(tmp_path)):
        file_paths = controller.file_handler.get_file_paths(
            root, file_paths, controller._supported_formats
        )
    assert len(file_paths[Category.AUDIO]) == 2
    filenames = [f[1] for f in file_paths[Category.AUDIO]]
    assert "file1" in filenames
    assert "file2" in filenames


def test_special_characters_in_paths(controller, tmp_path):
    # Handling of paths with special characters
    special_name = "fileäöü!@#$%^&()_+.mp3"
    special_file = tmp_path / special_name
    special_file.touch()
    file_paths = controller.file_handler.get_file_paths(
        str(tmp_path), {}, controller._supported_formats
    )
    assert len(file_paths[Category.AUDIO]) == 1
    assert file_paths[Category.AUDIO][0][1] == "fileäöü!@#$%^&()_+"
    assert file_paths[Category.AUDIO][0][2] == "mp3"


def test_output_directory_creation(controller, tmp_path):
    # Controller creates the output directory if it doesn't exist
    out_dir = tmp_path / "new_output_dir"
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "test.mp3").touch()
    assert not out_dir.exists()
    controller.run(
        input_path_args=[str(input_dir)],
        format="wav",
        output=str(out_dir),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )

    assert out_dir.exists()
    assert out_dir.is_dir()


def test_output_path_with_non_matching_extension_is_not_a_directory(
    controller, tmp_path
):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "track.mp3").touch()
    requested_output = tmp_path / "result.wav"

    controller.run(
        input_path_args=[str(input_dir)],
        format="mp3",
        output=str(requested_output),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )
    
    assert not requested_output.exists()
    assert Path(controller.output) == tmp_path


def test_numbered_markers_split_multiple_directories(controller, tmp_path):
    # -i -1 /path/one -2 /path/two :: The "-N" markers must start a new input
    dir1 = tmp_path / "dir1"
    dir2 = tmp_path / "dir2"
    dir1.mkdir()
    dir2.mkdir()
    (dir1 / "one.mp3").touch()
    (dir2 / "two.mp3").touch()

    out_dir = tmp_path / "out"
    controller.run(
        input_path_args=["-1", str(dir1), "-2", str(dir2)],
        format="wav",
        output=str(out_dir),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )

    assert controller.audio_converter.to_audio.call_count == 2
    assert out_dir.exists()


def test_multi_digit_marker_starts_new_path(controller, tmp_path):
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "one.mp3").touch()
    (dir_b / "two.mp3").touch()

    out_dir = tmp_path / "out"
    controller.run(
        input_path_args=["-1", str(dir_a), "-12", str(dir_b)],
        format="wav",
        output=str(out_dir),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )

    assert controller.audio_converter.to_audio.call_count == 2
    assert out_dir.exists()


def test_numbered_marker_before_single_path(controller, tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "test.mp3").touch()

    out_dir = tmp_path / "out"
    controller.run(
        input_path_args=["-1", str(input_dir)],
        format="wav",
        output=str(out_dir),
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )

    assert controller.audio_converter.to_audio.called
    assert out_dir.exists()


def test_file_handler_dissection(controller):
    # Assert FileHandler's ability to split paths correctly
    file_info = ("/tmp/test/", "file.some.ext", "mp3")
    joined = controller.file_handler.join_back(file_info)
    assert joined.endswith("file.some.ext.mp3")


def _run_dropzone(controller, input_path, output):
    controller.run(
        input_path_args=[input_path],
        format="mp3",
        output=output,
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=True,
        language=None,
        workers=1,
    )


def test_dropzone_relative_output_equal_to_input_is_rejected(
    controller, tmp_path, monkeypatch
):
    # -i . -o . -z must not watch its own output directory
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    monkeypatch.chdir(watch_dir)
    watched = MagicMock()
    monkeypatch.setattr(controller, "watch_dropzone", watched)

    with pytest.raises(SystemExit):
        _run_dropzone(controller, ".", ".")

    watched.assert_not_called()


def test_dropzone_relative_output_inside_input_is_rejected(
    controller, tmp_path, monkeypatch
):
    # -i /watch -o ./sub -z run from /watch must not watch /watch/sub
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    monkeypatch.chdir(watch_dir)
    watched = MagicMock()
    monkeypatch.setattr(controller, "watch_dropzone", watched)

    with pytest.raises(SystemExit):
        _run_dropzone(controller, str(watch_dir), "./sub")

    watched.assert_not_called()


def test_dropzone_distinct_relative_output_is_allowed(
    controller, tmp_path, monkeypatch
):
    # A relative output outside the watched directory must still be accepted
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    monkeypatch.chdir(watch_dir)
    watched = MagicMock()
    monkeypatch.setattr(controller, "watch_dropzone", watched)

    _run_dropzone(controller, ".", "../out")

    watched.assert_called_once_with(watch_dir)


def _run_single_file(controller, input_path, output=None):
    controller.run(
        input_path_args=[input_path],
        format="mp3",
        output=output,
        framerate=None,
        quality=None,
        split=None,
        merge=False,
        concat=False,
        delete=False,
        across=False,
        recursive=False,
        dropzone=False,
        language=None,
        workers=1,
    )


def test_relative_single_file_without_output_uses_working_directory(
    controller, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clip.mp4").touch()

    _run_single_file(controller, "clip.mp4")

    assert Path(controller.output) == tmp_path
    assert controller.audio_converter.to_audio.called


def test_relative_existing_file_as_output_uses_working_directory(
    controller, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "clip.mp4").touch()

    _run_single_file(controller, "clip.mp4", "clip.mp4")

    assert Path(controller.output) == tmp_path
    assert controller.audio_converter.to_audio.called


def test_relative_subdirectory_input_without_output_keeps_its_directory(
    controller, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    (subdir / "clip.mp4").touch()

    _run_single_file(controller, "subdir/clip.mp4")

    assert Path(controller.output) == subdir
    assert controller.audio_converter.to_audio.called


def test_missing_relative_input_is_not_joined_with_next_path(
    controller, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "existing.mp3").touch()

    with pytest.raises(FileNotFoundError) as excinfo:
        controller.run(
            input_path_args=["missing.mp3", "existing.mp3"],
            format="wav",
            output=str(tmp_path / "out"),
            framerate=None,
            quality=None,
            split=None,
            merge=False,
            concat=False,
            delete=False,
            across=False,
            recursive=False,
            dropzone=False,
            language=None,
            workers=1,
        )

    message = str(excinfo.value)
    assert "missing.mp3 existing.mp3" not in message
    assert "missing.mp3" in message
