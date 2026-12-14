"""Exceptions shared by the downloader, the extractors and the run loop."""


class DocumentError(Exception):
    """The document cannot be extracted. The message is shown to the user in the item's ``error`` field."""


class BudgetExceeded(Exception):
    """The user's maximum charge for the run does not cover this document (including its OCR pages)."""
