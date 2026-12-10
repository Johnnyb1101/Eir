"""Curated visuals with verified provenance and fingerprints."""

import logging
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path


_ASSETS = Path(__file__).resolve().parents[1] / "assets"
_LOGGER = logging.getLogger(__name__)
_CC_BY = "https://creativecommons.org/licenses/by/4.0/"
_DVIDS_RIGHTS = "https://www.dvidshub.net/about/copyright"
_DVIDS_NOTICE = (
    "The appearance of U.S. Department of War (DoW) visual information "
    "does not imply or constitute DoW endorsement."
)


@dataclass(frozen=True)
class VerifiedImage:
    data: bytes = field(repr=False)
    title: str
    description: str
    credit: str
    source_url: str
    license_url: str
    changes: str
    source_sha256: str = ""


@dataclass(frozen=True)
class _CatalogEntry:
    filename: str
    image_sha256: str
    title: str
    description: str
    credit: str
    source_url: str
    license_url: str
    changes: str

    def load(self, source_sha256=""):
        try:
            data = (_ASSETS / self.filename).read_bytes()
        except FileNotFoundError:
            _LOGGER.warning("Verified visual %s is missing", self.filename)
            return None
        if sha256(data).hexdigest() != self.image_sha256:
            _LOGGER.warning("Verified visual %s does not match its fingerprint", self.filename)
            return None
        return VerifiedImage(
            data=data,
            title=self.title,
            description=self.description,
            credit=self.credit,
            source_url=self.source_url,
            license_url=self.license_url,
            changes=self.changes,
            source_sha256=source_sha256,
        )


# Source entries apply only to the reviewed edition of the guideline.
_SOURCE_ENTRIES = {
    "a1e8ae0c8f538dfdd3e536828c2cc0a9f39c7d48e6b1220606b687b1e9c78524": (
        _CatalogEntry(
            filename="waveform-loss.png",
            image_sha256="f6721de90b0ae40d448d95c7d66b729998ec21c132ebdd6672b8c543c57bc4eb",
            title="Loss of the capnography waveform",
            description=(
                "Teaching schematic showing two end-tidal carbon dioxide (EtCO₂) waveform breaths "
                "followed by a flat line. The capnography axes show EtCO₂ and time without numeric values."
            ),
            credit="Teaching schematic | JTS Airway Management in Trauma CPG, Appendix G, p. 25",
            source_url=(
                "https://jts.health.mil/assets/docs/cpgs/"
                "Airway_Management_in_Trauma_28_Jan_2026_ID39.pdf#page=25"
            ),
            license_url="",
            changes="Original teaching schematic based on Appendix G.",
        ),
    ),
    "a9d89d081191297b15f231cb593c0a186b44ea43d4367815b4366afc0f09e1fc": (
        _CatalogEntry(
            filename="blunt-abdominal-assessment.png",
            image_sha256="24d85c4a26e668576d15bc41e099360ee8cea1e62b9b49184c8fbb52df2e9bab",
            title="Initial blunt abdominal trauma assessment by facility",
            description=(
                "Teaching schematic comparing the physical exam and focused assessment with sonography "
                "for trauma (FAST) in a forward surgical setting with CT when available at Role 3."
            ),
            credit="Teaching schematic | JTS Blunt Abdominal Trauma CPG, p. 2",
            source_url=(
                "https://jts.health.mil/assets/docs/cpgs/"
                "Blunt_Abdominal_Trauma_Splenectomy_Vaccination_13_May_2020_ID09.pdf#page=2"
            ),
            license_url="",
            changes="Original teaching schematic based on the assessment discussion.",
        ),
    ),
}

_REFERENCE_ENTRIES = (
    _CatalogEntry(
        filename="fast-morisons-pouch.png",
        image_sha256="dcbe035f550609a2a36dc5eb3d7930995d0a49f97d3fec6dc3a12aec6b8dd73e",
        title="Free fluid in Morison’s pouch on a FAST scan",
        description=(
            "Right upper quadrant focused assessment with sonography for trauma (FAST) ultrasound. "
            "A yellow arrow identifies free fluid in Morison’s pouch in the published case."
        ),
        credit="Stuart Douglas, Joseph Newbigging, and David Robertson | POCUS Journal (2016), Figure 1 | CC BY 4.0",
        source_url="https://pocusjournal.com/article/2016-01-03p13-14/douglas-et-al-figure-1/",
        license_url=_CC_BY,
        changes="Publisher image shown intact and proportionally scaled.",
    ),
    _CatalogEntry(
        filename="opa-insertion.png",
        image_sha256="7cfb32c4b75799fd98a35cc6fce2d0e9f38eb8853c9d93b63867f2aff69764dd",
        title="Positioning an oropharyngeal airway (OPA)",
        description="Side-view anatomy illustration of an oropharyngeal airway (OPA) being rotated into position.",
        credit="Open Critical Care and World Health Organization | CC BY 4.0",
        source_url="https://commons.wikimedia.org/wiki/File:Oral_pharyngeal_airway_(OPA)_insertion.png",
        license_url=_CC_BY,
        changes="Original illustration scaled to fit.",
    ),
    _CatalogEntry(
        filename="bag-mask-training.jpg",
        image_sha256="7ceaa558682546e6717b378b35cd6f86dbda3eab887d1ca22f76f1c8213ffc29",
        title="Bag-valve-mask ventilation training",
        description="A medic applies a bag-valve mask (BVM) to the mouth and nose of a casualty training manikin.",
        credit=f"Staff Sgt. William Reinier | DVIDS | Public domain\n{_DVIDS_NOTICE}",
        source_url=(
            "https://www.dvidshub.net/image/3305728/special-operations-medics-refine-tactical-combat-casualty-care"
        ),
        license_url=_DVIDS_RIGHTS,
        changes="Publisher photo scaled to fit.",
    ),
    _CatalogEntry(
        filename="igel-manikin.jpg",
        image_sha256="214fc496a35488832bfb0d89f1449b9d62e33e17e7d49279516c9137e36fe0b8",
        title="Supraglottic airway (i-gel) training",
        description="A combat medic holds a green-tipped i-gel supraglottic airway (SGA) over a training manikin.",
        credit=f"Sgt. Jonathan Perdelwitz | DVIDS | Public domain\n{_DVIDS_NOTICE}",
        source_url="https://www.dvidshub.net/image/6660001/kfor-medics-conduct-airway-management-training",
        license_url=_DVIDS_RIGHTS,
        changes="Publisher photo scaled to fit.",
    ),
)


def source_images(documents) -> tuple[VerifiedImage, ...]:
    """Return eligible source visuals in the caller's document priority order."""
    fingerprints = dict.fromkeys(document.sha256 for document in documents)
    return tuple(
        image
        for fingerprint in fingerprints
        for entry in _SOURCE_ENTRIES.get(fingerprint, ())
        if (image := entry.load(fingerprint)) is not None
    )


def reference_images() -> tuple[VerifiedImage, ...]:
    """Return eligible reference visuals for a slide without a matching source visual."""
    return tuple(image for entry in _REFERENCE_ENTRIES if (image := entry.load()) is not None)
