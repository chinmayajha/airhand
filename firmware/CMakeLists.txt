cmake_minimum_required(VERSION 3.16)

# Read VERSION_MAJOR / VERSION_MINOR / PATCHLEVEL from firmware/VERSION (single source of truth).
file(STRINGS "${CMAKE_CURRENT_LIST_DIR}/VERSION" _ver_lines)
foreach(_line ${_ver_lines})
    if(_line MATCHES "^VERSION_MAJOR *= *([0-9]+)")
        set(_ver_major "${CMAKE_MATCH_1}")
    elseif(_line MATCHES "^VERSION_MINOR *= *([0-9]+)")
        set(_ver_minor "${CMAKE_MATCH_1}")
    elseif(_line MATCHES "^PATCHLEVEL *= *([0-9]+)")
        set(_ver_patch "${CMAKE_MATCH_1}")
    endif()
endforeach()
set(PROJECT_VER "${_ver_major}.${_ver_minor}.${_ver_patch}")

include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(airhand)
