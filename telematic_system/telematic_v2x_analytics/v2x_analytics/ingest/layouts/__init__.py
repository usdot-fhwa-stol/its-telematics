"""S3 layouts by their V2X_S3_LAYOUT name. Each entry takes the Settings and returns the
layouts (streams of files) to ingest, one S3Ingestor each."""

from . import ode

LAYOUTS = {"ode": ode.layouts}
