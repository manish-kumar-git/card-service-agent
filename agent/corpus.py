"""Load the policy corpus into citable sentences.

Two decisions live here:

1. Trust is an allowlist. A document is citable only if its header carries a
   version with no DRAFT marker, an effective date and an owner. Anything else
   is left out of the index and out of the model's context.
2. The unit of citation is one sentence (one bullet, one table row). The model
   cites a sentence id and code supplies the quote.
"""
import re
from dataclasses import dataclass, field
from pathlib import Path

CORPUS_DIR = Path(__file__).resolve().parent.parent / "data" / "policy_corpus"
PRODUCTS = ("Classic", "Signature", "Personal Loan")

_HEADER = re.compile(
    r"Document ID: (?P<id>\S+) \| Version (?P<version>[\d.]+)(?P<draft> DRAFT)?"
    r"(?: \| Effective (?P<effective>\S+))? \| Owner: (?P<owner>.+)"
)
_SENTENCE_END = re.compile(r"(?<=[.!?:])\s+(?=[A-Z])")
_LIST_ITEM = re.compile(r"^(?:-|\d+\.)\s+")


@dataclass
class Sentence:
    id: str  # "POL-FEE-007#3"
    doc_id: str
    heading: str  # section heading, used as context and for its numbers
    text: str
    lead: str = ""  # the "While a dispute is open:" line above a bullet
    products: frozenset = frozenset()


@dataclass
class Section:
    doc_id: str
    title: str
    heading: str
    products: frozenset
    sentences: list = field(default_factory=list)

    @property
    def search_text(self) -> str:
        return " ".join([self.title, self.heading] + [s.lead + " " + s.text for s in self.sentences])


@dataclass
class Document:
    id: str
    title: str
    version: str
    effective: str | None
    owner: str
    citable: bool
    reason: str
    sections: list = field(default_factory=list)


def _products_in(text: str) -> frozenset:
    return frozenset(p for p in PRODUCTS if re.search(rf"\b{p}\b", text))


def _split_sentences(paragraph: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(paragraph) if part.strip()]


def parse_document(path: Path) -> Document:
    lines = path.read_text().splitlines()
    title = lines[0].lstrip("# ").strip()
    header = _HEADER.search(lines[1])
    if not header:
        return Document(path.stem, title, "", None, "", False, "no document header")

    if header["draft"]:
        citable, reason = False, "marked DRAFT"
    elif not header["effective"]:
        citable, reason = False, "no effective date"
    else:
        citable, reason = True, "version, effective date and owner present"
    doc = Document(header["id"], title, header["version"], header["effective"], header["owner"].strip(), citable, reason)

    section = Section(doc.id, title, "", frozenset())
    doc.sections.append(section)
    counter = 0
    paragraph: list[str] = []
    lead = ""
    table_header_seen = False

    def add(text: str, with_lead: str = ""):
        nonlocal counter
        counter += 1
        products = section.products | _products_in(text)
        section.sentences.append(Sentence(f"{doc.id}#{counter}", doc.id, section.heading, text, with_lead, products))

    def flush_paragraph():
        nonlocal lead
        if not paragraph:
            return
        sentences = _split_sentences(" ".join(paragraph))
        paragraph.clear()
        for sentence in sentences:
            add(sentence)
        lead = sentences[-1] if sentences[-1].endswith(":") else ""

    for raw in lines[2:]:
        line = raw.rstrip()
        if not line.strip():
            flush_paragraph()
            continue
        if line.startswith("## "):
            flush_paragraph()
            heading = line[3:].strip()
            section = Section(doc.id, title, heading, _products_in(heading))
            doc.sections.append(section)
            lead, table_header_seen = "", False
        elif line.startswith("|"):
            flush_paragraph()
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if set("".join(cells)) <= set("-: "):
                continue  # the |---|---| separator row
            if not table_header_seen:
                table_header_seen = True  # column names carry no policy
                continue
            add(": ".join(cells))
        elif _LIST_ITEM.match(line):
            flush_paragraph()  # sets `lead` when the paragraph ended with ":"
            add(_LIST_ITEM.sub("", line).strip(), lead)
        elif line.startswith(" ") and section.sentences and not paragraph:
            section.sentences[-1].text += " " + line.strip()  # wrapped bullet
            last = section.sentences[-1]
            last.products = last.products | _products_in(last.text)
        else:
            paragraph.append(line.strip())
    flush_paragraph()
    doc.sections = [s for s in doc.sections if s.sentences]
    return doc


class Corpus:
    def __init__(self, directory: Path = CORPUS_DIR):
        self.documents = [parse_document(p) for p in sorted(directory.glob("*.md"))]
        self.citable = [d for d in self.documents if d.citable]
        self.excluded = [d for d in self.documents if not d.citable]
        self.sections = [s for d in self.citable for s in d.sections]
        self.sentences = {s.id: s for section in self.sections for s in section.sentences}
        self.versions = {d.id: d.version for d in self.documents}

    def find(self, doc_id: str, contains: str) -> Sentence:
        """The one citable sentence in a document that contains this text.

        Rules pin their citations with this. If policy wording changes, the
        lookup fails at start-up instead of the rule silently drifting.
        """
        matches = [s for s in self.sentences.values() if s.doc_id == doc_id and contains in s.text]
        if len(matches) != 1:
            raise LookupError(f"{doc_id}: expected one sentence containing {contains!r}, found {len(matches)}")
        return matches[0]

    def trust_report(self) -> str:
        rows = [f"{'citable ' if d.citable else 'EXCLUDED'}  {d.id:<12} v{d.version:<5} {d.reason}" for d in self.documents]
        return "\n".join(rows)


def offered_sentences(sections, product: str | None) -> list:
    """The sentences shown to the model: rows about another product are removed."""
    return [
        sentence
        for section in sections
        for sentence in section.sentences
        if not sentence.products or product in sentence.products
    ]


if __name__ == "__main__":
    corpus = Corpus()
    print(corpus.trust_report())
    print(f"\n{len(corpus.sections)} sections, {len(corpus.sentences)} citable sentences")
