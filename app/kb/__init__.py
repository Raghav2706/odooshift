"""Version-delta knowledge base.

The registry is data-driven: adding support for a new version pair means adding
one ``rules_<source>_to_<target>.py`` module that registers its rules, and
nothing else in the codebase changes.
"""
