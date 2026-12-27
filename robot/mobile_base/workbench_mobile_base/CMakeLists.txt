cmake_minimum_required(VERSION 3.16)
project(workbench_mobile_base CXX)

# Issue #540: four-module steer-drive controller for Revision D.
#
# The kinematics and odometry core is ROS-free on purpose so its refusals can be
# compiled and tested wherever a C++ compiler and gtest exist. The ros2_control
# plugin needs controller_interface/hardware_interface, which only the
# full-stack image carries, so it is guarded like workbench_mobile_base_hardware.

if(CMAKE_CXX_COMPILER_ID MATCHES "GNU|Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_library(steer_drive_model STATIC src/steer_drive_model.cpp)
target_include_directories(steer_drive_model PUBLIC
  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
  $<INSTALL_INTERFACE:include>)

# ---------------------------------------------------------------------- tests
find_package(GTest QUIET)
option(WORKBENCH_STEER_DRIVE_TESTS "Build the ROS-free steer-drive tests" ON)

if(WORKBENCH_STEER_DRIVE_TESTS AND GTest_FOUND)
  enable_testing()
  add_executable(test_steer_drive_model test/test_steer_drive_model.cpp)
  target_link_libraries(test_steer_drive_model steer_drive_model GTest::gtest GTest::gtest_main)
  add_test(NAME steer_drive_model COMMAND test_steer_drive_model)
elseif(WORKBENCH_STEER_DRIVE_TESTS)
  message(STATUS "GTest not found; the ROS-free steer-drive tests are not built")
endif()

# --------------------------------------------------------------------- plugin
find_package(ament_cmake QUIET)
find_package(controller_interface QUIET)
find_package(hardware_interface QUIET)
find_package(pluginlib QUIET)
find_package(rclcpp QUIET)
find_package(rclcpp_lifecycle QUIET)
find_package(realtime_tools QUIET)
find_package(geometry_msgs QUIET)
find_package(nav_msgs QUIET)
find_package(tf2_ros QUIET)

set(WORKBENCH_ROS_CONTROL_FOUND FALSE)
if(ament_cmake_FOUND
   AND controller_interface_FOUND
   AND hardware_interface_FOUND
   AND pluginlib_FOUND
   AND rclcpp_FOUND
   AND rclcpp_lifecycle_FOUND
   AND realtime_tools_FOUND
   AND geometry_msgs_FOUND
   AND nav_msgs_FOUND
   AND tf2_ros_FOUND)
  set(WORKBENCH_ROS_CONTROL_FOUND TRUE)
endif()

if(WORKBENCH_ROS_CONTROL_FOUND)
  add_library(workbench_mobile_base SHARED
    src/steer_drive_controller.cpp
    src/steer_drive_model.cpp)
  target_include_directories(workbench_mobile_base PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
    $<INSTALL_INTERFACE:include>)
  target_link_libraries(workbench_mobile_base
    controller_interface::controller_interface
    hardware_interface::hardware_interface
    pluginlib::pluginlib
    rclcpp::rclcpp
    rclcpp_lifecycle::rclcpp_lifecycle
    realtime_tools::realtime_tools
    ${geometry_msgs_TARGETS}
    ${nav_msgs_TARGETS}
    tf2_ros::tf2_ros)

  pluginlib_export_plugin_description_file(
    controller_interface workbench_mobile_base.xml)

  install(DIRECTORY include/ DESTINATION include)
  install(DIRECTORY config/ DESTINATION share/${PROJECT_NAME}/config)
  install(TARGETS workbench_mobile_base steer_drive_model
    EXPORT workbench_mobile_base_targets
    ARCHIVE DESTINATION lib
    LIBRARY DESTINATION lib
    RUNTIME DESTINATION bin)
  install(EXPORT workbench_mobile_base_targets
    DESTINATION share/${PROJECT_NAME}/cmake)
  ament_export_targets(workbench_mobile_base_targets HAS_LIBRARY_TARGET)
  ament_export_dependencies(
    controller_interface hardware_interface pluginlib rclcpp rclcpp_lifecycle
    realtime_tools geometry_msgs nav_msgs tf2_ros)
  ament_package()
else()
  message(STATUS
    "ros2_control or ament_cmake not found; the controller plugin is not built, only the "
    "ROS-free core and its tests. The full-stack image builds both.")
  install(DIRECTORY include/ DESTINATION include)
  install(TARGETS steer_drive_model ARCHIVE DESTINATION lib)
  if(ament_cmake_FOUND)
    ament_package()
  endif()
endif()
