"""Фикстуры для фидов opds."""

import os

import pytest
from lxml import etree


@pytest.fixture
def opds_1_2(test_rootlib):
    """Грамматика для OPDS версии 1.2.

    Загружает RelaxNG-грамматику для OPDS версии 1.2.

    :scope: function
    :returns: RelaxNG
    :rtype: lxml.etree.RelaxNG
    """
    relaxng_doc = etree.parse(os.path.join(test_rootlib, "opds1.2.rng"))
    return relaxng_doc
