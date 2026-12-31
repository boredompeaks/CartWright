"""Load the deployment's .env file."""

from dotenv import load_dotenv


def load():
    # load_dotenv searches upwards from its caller's directory, so this file must
    # stay directly in config/: that finds config/.env, then backend/.env.
    load_dotenv()
