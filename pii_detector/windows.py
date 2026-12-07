"""Bounded NLP windows with overlapping context and original document coordinates."""

WINDOW = 12_000
OVERLAP = 1_024


def windows(text, size=WINDOW, overlap=OVERLAP):
    core = 0
    while core < len(text):
        limit = min(core + size, len(text))
        end = limit
        if end < len(text):
            while end > core and not (text[end].isspace() or text[end - 1].isspace()):
                end -= 1
            if end == core:
                end = limit
        left = max(0, core - overlap)
        right = min(len(text), end + overlap)
        yield core, end, left, right
        core = end


def project(findings, core, end, left):
    for span in findings:
        if left + span.start < end and left + span.end > core:
            span.start += left
            span.end += left
            yield core, span


def merge_windows(results):
    results.sort(key=lambda item: (item[1].start, -item[1].end, -item[1].score))
    merged = []
    latest = {}
    for core, span in results:
        previous = latest.get(span.entity_type)
        if previous:
            source, prior = previous
            if span.end <= prior.end:
                continue
            if source != core and span.start < prior.end:
                prior.end = span.end
                prior.score = max(prior.score, span.score)
                latest[span.entity_type] = core, prior
                continue
        merged.append(span)
        latest[span.entity_type] = core, span
    return merged
