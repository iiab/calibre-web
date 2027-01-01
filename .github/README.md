# Calibre-Web on IIAB

Calibre-Web is a web app that offers a clean and intuitive interface for browsing, reading, and downloading eBooks using a valid [Calibre](https://calibre-ebook.com) database.

*This software is a friendly fork of [Calibre-Web](https://github.com/janeczku/calibre-web) designed to be run inside of an Internet-in-a-Box.*

![Main screen](https://github.com/janeczku/calibre-web/wiki/images/main_screen.png)

## Features

- Mainline [Calibre-Web features](https://github.com/janeczku/calibre-web?tab=readme-ov-file#features)
- Not just books but also learning [videos, audiocasts and images](https://github.com/iiab/calibre-web/wiki#videos-and-images) most needed by your community or family
- Downloading [online media](https://github.com/iiab/calibre-web/wiki#download-online-media)

## Installation

1. If you don't have an existing IIAB, start here:

   <https://github.com/iiab/calibre-web/wiki#wrench-installation>

2. Installing on an existing Internet-in-a-Box (IIAB):

   <https://github.com/iiab/iiab/blob/master/roles/calibre-web/README.rst>

## Quick Start

0. Read the [NEW Install Instructions](#installation) above for IIAB Calibre-Web!
1. **Access Calibre-Web**: Open your browser and navigate to:

   ```
   http://localhost:8083
   ```

   or for the OPDS catalog:

   ```
   http://localhost:8083/opds
   ```

2. **Log in**: Use the default admin credentials:
   - **Username:** Admin
   - **Password:** changeme
3. **Database Setup**: This IIAB fork uses `/library/calibre-web` as the default Calibre library location. Place your Calibre library, including `metadata.db`, in that directory. Use the bundled IIAB sample at `defaults/metadata.db`; `library/metadata.db` is upstream Calibre-Web's sample and is not used by IIAB or these setup steps.
4. **Configure Calibre Database**: No database location configuration is required. IIAB's `calibre-web` role sets the library to `{{ content_base }}/calibre-web` (default `/library/calibre-web`), and the location is not editable in the web interface.
5. **Google Drive Integration**: For hosting your Calibre library on Google Drive, refer to the [Google Drive integration guide](https://github.com/iiab/calibre-web/wiki/G-Drive-Setup#using-google-drive-integration).
6. **Admin Configuration**: Configure your instance via the admin page, referring to the [Basic Configuration](https://github.com/iiab/calibre-web/wiki/Configuration#basic-configuration) and [UI Configuration](https://github.com/iiab/calibre-web/wiki/Configuration#ui-configuration) guides.
7. **Video Downloads**: YouTube changes often, so Calibre-Web updates its downloader (yt-dlp) by itself when you download a video, at most every 36 hours. With IIAB, there is nothing to set up. If downloads stop working, look at the end of `/var/log/calibre-web/xklb.log` (or `/var/log/xklb.log` on older installs).

**Upgrading:** the library folder can no longer be changed in the web interface, and new installs use
`/library/calibre-web` (or `{{ content_base }}/calibre-web`). Existing installations keep the path stored
in `app.db`, so either leave the library in its current folder, or move `metadata.db` and all book folders
to the new folder and update `app.db` with
`python3 scripts/iiab_appdb.py configure --db app.db --library <new folder>` (IIAB's `calibre-web` role
does this automatically). If you used "Separate Book Files from Library", move those book folders into
the library folder too.

**Replacing the library:** if you put a different library in that folder, click Save in **Admin → Edit
Calibre Database Configuration**. This clears the read marks, shelf contents and download history of the
old library, which would otherwise show up on the wrong books. After repairing the same library with
`calibredb restore_database`, don't click Save there, or you lose them.

**Google Drive:** Calibre-Web downloads your Drive's `metadata.db` only if there is none in the
library folder. Move the sample `metadata.db` away before you turn on Google Drive.

## Setup for IIAB-less Calibre-Web

Please note that this version of Calibre-Web is primarily for installation through IIAB. However, we do maintain this documentation to allow an IIAB-less setup of Calibre-Web. Currently this is done solely for our integration test workflow. This setup has been tested on openSUSE Tumbleweed.

1. Clone the repository

```bash
https://github.com/iiab/calibre-web.git
```

2. Enter the directory where you clone the repository

```bash
cd calibre-web/
```

3. Create the virtual environment and activate it

```bash
python3 -m venv venv
source /venv/bin/activate
```

4. Install all the dependencies

```bash
pip install -r requirements.txt
```

5. Copy the database

```bash
cp defaults/app.db app.db
```

6. Create the needed library directories, and copy metadata.db

```bash
sudo mkdir -p /library/calibre-web
sudo mkdir /library/downloads/
sudo cp defaults/metadata.db /library/calibre-web/metadata.db
sudo cp defaults/metadata_db_prefs_backup.json /library/calibre-web/
sudo chown user_running_calibre-web /library/calibre-web
sudo chown user_running_calibre-web /library/calibre-web/metadata.db
sudo chown user_running_calibre-web /library/calibre-web/metadata_db_prefs_backup.json
sudo chown user_running_calibre-web /library/downloads/
```

Make sure to replace user_running_calibre-web with the correct username.

7. Create the log file

`lb-wrapper` writes to `/var/log/xklb.log` by default, and cannot update yt-dlp if its log is not writable. Step 8 sets `XKLB_LOG_FILE` to `/var/log/calibre-web/xklb.log`, as IIAB does.

```bash
sudo mkdir -p /var/log/calibre-web
sudo touch /var/log/calibre-web/calibre-web.log
sudo chown user_running_calibre-web /var/log/calibre-web
sudo chown user_running_calibre-web /var/log/calibre-web/calibre-web.log
```

Make sure to replace user_running_calibre-web with the correct username.

8. Finally, run calibre-web

```bash
XKLB_LOG_FILE=/var/log/calibre-web/xklb.log nohup python3 cps.py &
```

Calibre-Web downloads videos with `scripts/lb-wrapper` from this folder, using the `lb` and `yt-dlp` that `requirements.txt` installs in the virtual environment. A video is asked for at 480p, which means the largest picture size its site offers up to 480p, or the smallest above that, and in H.264 where the site has that size in H.264. Files that Calibre-Web takes (MP4, WebM and MKV) come before any other kind, whatever their size. When YouTube refuses a video and a web archive has a copy, `lb` takes the copy. For another size, set `VIDEO_RESOLUTION`, for example to `720`. To add yt-dlp options, set `YT_DLP_EXTRA_OPTIONS`, for example to `--limit-rate=1M`, each in its long form with `=` before its value. To change the script itself, set `LB_WRAPPER` to a copy of `scripts/lb-wrapper` under another name in the same folder, made again after each upgrade. See [yt-dlp Updates](#yt-dlp-updates) if the user running Calibre-Web cannot write to the `scripts` folder.

9. Open your favorite browser to localhost:8083. You should see the Internet-in-a-Box branded Calibre-Web running. Login with:

- Username: admin
- Password: changeme

## yt-dlp Updates

At most every 36 hours, a video download updates yt-dlp to its latest nightly release. By default, Calibre-Web records the update timestamp in `scripts/stamp-yt-dlp-update.timer`. If the user running Calibre-Web cannot write to the `scripts` folder, set `YT_DLP_UPDATE_TIMESTAMP_FILE` to a writable location before starting Calibre-Web:

```bash
sudo mkdir -p /var/lib/calibre-web
sudo chown user_running_calibre-web /var/lib/calibre-web
export YT_DLP_UPDATE_TIMESTAMP_FILE=/var/lib/calibre-web/stamp-yt-dlp-update.timer
```

IIAB configures this automatically, so no setup is needed for IIAB installations.

## Requirements

- **IIAB**: IIAB Calibre-Web is designed for running on top of an Internet-in-a-Box install
- **Python Version**: Ensure you have Python 3.10 or newer (3.12 or newer to download videos).
- **Imagemagick**: Required for cover extraction from EPUBs. Windows users may also need to install [Ghostscript](https://ghostscript.com/releases/gsdnld.html) for PDF cover extraction.
- **Optional Tools**:
  - **Calibre desktop program**: Recommended for on-the-fly conversion and metadata editing. Set the path to Calibre’s converter tool on the setup page.
  - **Kepubify tool**: Needed for Kobo device support. Download the tool and place the binary in `/opt/kepubify` on Linux or `C:\Program Files\kepubify` on Windows.

## Docker Images

[IIAB Calibre-Web](#installation) does not support Docker.

## Contributor Recognition

We would like to thank all the contributors and maintainers of Calibre-Web for their valuable input and dedication to the project. Your contributions are greatly appreciated:

- [janeczku/calibre-web](https://github.com/janeczku/calibre-web/graphs/contributors)
- [iiab/calibre-web](https://github.com/iiab/calibre-web/graphs/contributors)

## Integration tests

#### Test plans

You can find the current test plan under in the [features](features) directory. Currently, there is only one test plan, which is [basic_behavior.feature](features/basic_behavior.feature).

Here what the layout of an example test plan looks like looks like:

```
Feature: Basic behavior
    Testing basic behavior like showing home page and login

    Scenario: Home Page
        Given Calibre-Web is running
        When I go to the home page

        Then I should not see the error message
        And see homepage information
```

A scenario is a specific test. Depending on the test, some things are taken as given, when an action is performed, then a certain state is reached.

#### How the tests are implemented

The tests are implemented using pytest-splinter, pytest-bdd and Selenium. The gist of all of this is to say that these are tests using [behavior-driven development](https://en.wikipedia.org/wiki/Behavior-driven_development). Pytest-splinter is the main driver of the tests, it is what is really driving the browser through the use of Selenium.

Currently, we are limited to using Firefox and Chrome as a result of Splinter (a dependency of pytest-splinter) not supporting Chromium. If this were to change in the future though, we would probably rather use Chromium over Chrome as that is the default browser used with Raspberry Pi.

You can see tests in the [/tests/functional](tests/functional) directory. Currently there is only one test file, [test_basic_behavior.py](tests/functional/test_basic_behavior.py).

Here is an example of one test:

```
@scenario('basic_behavior.feature', 'Home Page')
def test_home_page():
    """Home Page."""


@given('Calibre-Web is running')
def _(step_context):
    """Calibre-Web is running."""
    step_context['ip_address'] = 'localhost:8083'


@when('I go to the home page')
def _(browser, step_context):
    """I go to the home page."""
    url = urljoin("".join(['http://', str(step_context['ip_address'])]), '/')
    browser.visit(url)


@then('I should not see the error message')
def _(browser, step_context):
    """I should not see the error message."""

@then('see homepage information')
def _(browser):
    """see homepage information."""
    print("!!!!!!!")
    print(browser.title)
    print(browser.url)
    print("!!!!!!!")
    assert browser.is_text_present('Books'), 'Book test'
```

If you compare this test to the test I showed you in this test plan, then you will see that is pretty much exactly the same. Especially pay attention to the fixtures (the lines that begin with @).

#### Prerequisites

1. **Install Chrome and/or Firefox to enable Selenium testing**:

    - [Install Chrome for Ubuntu](https://linuxcapable.com/install-google-chrome-on-ubuntu-linux/) and/or

    - [Install Firefox](https://support.mozilla.org/en-US/kb/install-firefox-linux#w_install-firefox-deb-package-for-debian-based-distributions-recommended) [NB: If you are on Ubuntu Deskop you must remove the Firefox Snap with `sudo snap remove firefox`, or else the tests will fail]

2. **Enter into the directory where Calibre-Web is located**:

    ```
    cd /usr/local/calibre-web-py3
    ```

3. **Install the integration test requirements in the same virtual environment**:

   ```
   pip install -r integration-tests-requirements.txt
   ```

#### Running the tests

   If you want to watch the test run

   ```
   pytest -s --splinter-webdriver chrome
   ```

   And/or you can just run headless:

   ```
   pytest -s --splinter-webdriver chrome --splinter-headless
```

To run the tests with the Firefox browser instead, replace chrome with firefox.

## Contributing to Calibre-Web

To contribute, please check our [Contributing Guidelines](https://github.com/iiab/calibre-web/blob/master/CONTRIBUTING.md). We welcome issues, feature requests, and pull requests from the community.

### Reporting Bugs

If you encounter bugs or issues, please report them in the [issues section](https://github.com/iiab/calibre-web/issues) of the repository. Be sure to include detailed information about your setup and the problem encountered.

If your problem is generic to the [upstream janeczku/calibre-web](https://github.com/janeczku/calibre-web/issues) you may wish to report your issue there.

### Feature Requests

We welcome suggestions for new features. Please create a new issue in the repository to discuss your ideas.

## Additional Resources

- **Documentation**: Comprehensive documentation is available on the [IIAB Calibre-Web wiki](https://github.com/iiab/calibre-web/wiki) and the [upstream Calibre-Web wiki](https://github.com/janeczku/calibre-web/wiki/).
- **Community Contributions**: Explore the [community contributions](https://github.com/iiab/calibre-web/pulls) to see ongoing work and how you can get involved.

---

Thank you for using Calibre-Web! We hope you enjoy managing your eBook library with our tool.
