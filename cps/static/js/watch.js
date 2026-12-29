/* This file is part of the Calibre-Web (https://github.com/janeczku/calibre-web)
 *
 *  This program is free software: you can redistribute it and/or modify
 *  it under the terms of the GNU General Public License as published by
 *  the Free Software Foundation, either version 3 of the License, or
 *  (at your option) any later version.
 *
 *  This program is distributed in the hope that it will be useful,
 *  but WITHOUT ANY WARRANTY; without even the implied warranty of
 *  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 *  GNU General Public License for more details.
 *
 *  You should have received a copy of the GNU General Public License
 *  along with this program. If not, see <http://www.gnu.org/licenses/>.
 */

/* The page of a video. Its address may end with the moment to start at, such as #t=90 (seconds). */
(function () {
    "use strict";

    var video = document.getElementById("video");
    var unplayable = document.getElementById("unplayable");
    // whether the file holds a picture, once the server has looked
    var hasPicture = false;

    // the browser itself goes to the moment, as it does when a link opens the bare file
    function goToMoment() {
        if (/^#t=/.test(location.hash)) {
            video.src = video.src.split("#")[0] + location.hash;
        }
    }

    function check() {
        // a connection that was lost halfway says nothing of the video
        var failed = video.error && video.error.code !== video.error.MEDIA_ERR_NETWORK;
        // some browsers play the sound alone when they can't show the picture
        var blind = hasPicture && video.readyState > 0 && !video.videoWidth;
        unplayable.hidden = !failed && !blind;
    }

    // Subtitles take the server a while, and it turns a visitor away when enough others wait.
    // Gives a function that asks again three seconds later, for a minute in all
    function patient(ask) {
        var tries = 20;
        return function () {
            if (tries > 0) {
                tries -= 1;
                setTimeout(ask, 3000, tries);
            }
        };
    }

    function offer(subtitle) {
        var track = document.createElement("track");
        track.kind = "subtitles";
        track.label = subtitle.label;
        track.srclang = subtitle.srclang;
        track.src = subtitle.src;
        track.addEventListener("error", patient(function (tries) {
            // the same address again would change nothing
            track.src = subtitle.src + "?try=" + tries;
        }));
        video.appendChild(track);
    }

    function list() {
        var request = new XMLHttpRequest();
        request.open("GET", video.getAttribute("data-subtitles"));
        // which gives nothing when the page to log in comes instead
        request.responseType = "json";
        request.onload = function () {
            var answer = request.response;
            if (request.status === 503) {
                listAgain();
            } else if (request.status === 200 && answer) {
                hasPicture = answer.has_picture;
                answer.tracks.forEach(offer);
                check();
            }
        };
        request.send();
    }
    var listAgain = patient(list);

    video.addEventListener("error", check);
    video.addEventListener("loadedmetadata", check);
    window.addEventListener("hashchange", goToMoment);
    goToMoment();
    // the video may have been faster than this script
    check();
    list();
    // the space bar and the arrow keys work at once, as they do on the bare file
    video.focus();
}());
