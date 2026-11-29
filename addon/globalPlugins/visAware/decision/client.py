# Copyright (C) 2026 Cary-rowen <cary-rowen@outlook.com>
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

from .engine import DecisionHandler
from .types import DecisionClient


def createDecisionClient() -> DecisionClient:
	"""Capture the configured client on the NVDA main thread; evaluate on a worker."""
	return DecisionHandler.createClient()
