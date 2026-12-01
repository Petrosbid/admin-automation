import re


_RESOLUTION = re.compile(r"(?<!\d)(2160p|1080p|720p|576p|540p|480p|360p)(?!\d)", re.I)


def matches_folder_resolution(filename: str, folder_name: str) -> bool:
    """Reject an episode template explicitly tagged with another resolution."""
    folder = _RESOLUTION.search(folder_name)
    if not folder:
        return True
    return all(tag.lower() == folder[1].lower() for tag in _RESOLUTION.findall(filename))
