"""Ownership sync.

Keeps CRM parent/child (ownership) links in line with what an operator's public
website says it operates. Scrape -> match -> propose -> human review -> write.
Nothing is written to the CRM without an explicit approval in the review app.
"""

__version__ = "1.0.0"
