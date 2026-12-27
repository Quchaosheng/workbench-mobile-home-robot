// ros2_control chainable controller for the four-module steer-drive base
// (Issue #540).
//
// The controller is a lifecycle and interface shell around SteerDriveModel.
// It subscribes to /cmd_vel, writes one steering position and one drive
// velocity per module, publishes wheel odometry and the odom -> base_frame
// transform, and refuses a command it cannot satisfy instead of clamping it.
// It makes no localisation, mapping or obstacle-avoidance claim.
#ifndef WORKBENCH_MOBILE_BASE__STEER_DRIVE_CONTROLLER_HPP_
#define WORKBENCH_MOBILE_BASE__STEER_DRIVE_CONTROLLER_HPP_

#include <memory>
#include <optional>
#include <string>
#include <vector>

#include "controller_interface/chainable_controller_interface.hpp"
#include "geometry_msgs/msg/twist.hpp"
#include "nav_msgs/msg/odometry.hpp"
#include "rclcpp/rclcpp.hpp"
#include "realtime_tools/realtime_publisher.hpp"
#include "realtime_tools/realtime_thread_safe_box.hpp"
#include "tf2_ros/transform_broadcaster.h"
#include "workbench_mobile_base/steer_drive_model.hpp"

namespace workbench_mobile_base
{
/// A Twist plus the clock reading at which it arrived. geometry_msgs/Twist has
/// no header, so the arrival time is what the command timeout compares against.
struct CommandMessage
{
  geometry_msgs::msg::Twist twist;
  double stamp_s{0.0};

  CommandMessage()
  : twist(rosidl_runtime_cpp::MessageInitialization::ALL), stamp_s(0.0)
  {
  }
};

class SteerDriveController : public controller_interface::ChainableControllerInterface
{
public:
  SteerDriveController() = default;

  controller_interface::InterfaceConfiguration command_interface_configuration() const override;
  controller_interface::InterfaceConfiguration state_interface_configuration() const override;

  controller_interface::CallbackReturn on_init() override;
  controller_interface::CallbackReturn on_configure(
    const rclcpp_lifecycle::State & previous_state) override;
  controller_interface::CallbackReturn on_activate(
    const rclcpp_lifecycle::State & previous_state) override;
  controller_interface::CallbackReturn on_deactivate(
    const rclcpp_lifecycle::State & previous_state) override;
  controller_interface::CallbackReturn on_cleanup(
    const rclcpp_lifecycle::State & previous_state) override;
  controller_interface::CallbackReturn on_error(
    const rclcpp_lifecycle::State & previous_state) override;

  controller_interface::return_type update_reference_from_subscribers(
    const rclcpp::Time & time, const rclcpp::Duration & period) override;
  controller_interface::return_type update_and_write_commands(
    const rclcpp::Time & time, const rclcpp::Duration & period) override;

protected:
  bool on_set_chained_mode(bool chained_mode) override;
  std::vector<hardware_interface::CommandInterface::SharedPtr>
  on_export_reference_interfaces_list() override;
  std::vector<hardware_interface::StateInterface::SharedPtr>
  on_export_state_interfaces_list() override;

private:
  /// Read and validate every parameter. Returns false with a logged reason
  /// instead of defaulting a missing geometry or limit.
  bool read_parameters();
  void reset_command_references();
  /// Write a safe stop: zero drive velocity, steering held at the measured
  /// angle where one is available. The last accepted command is never reused.
  bool write_stop(const std::vector<double> & current_steering);
  bool write_commands(const std::vector<ModuleCommand> & commands);
  void publish_odometry(const rclcpp::Time & time, const OdometryState & state);

  std::optional<SteerDriveModel> model_;
  Config config_;
  std::string odom_frame_{"odom"};
  std::string base_frame_{"base_footprint"};
  std::string cmd_vel_topic_{"/cmd_vel"};
  std::string odom_topic_{"/odom"};
  double publish_rate_hz_{50.0};
  double cmd_vel_timeout_s_{0.5};

  rclcpp::Subscription<geometry_msgs::msg::Twist>::SharedPtr cmd_vel_subscription_;
  std::shared_ptr<realtime_tools::RealtimePublisher<nav_msgs::msg::Odometry>> odometry_publisher_;
  std::shared_ptr<tf2_ros::TransformBroadcaster> transform_broadcaster_;
  realtime_tools::RealtimeThreadSafeBox<CommandMessage> received_command_;
  bool subscriber_active_{false};
  bool have_published_{false};
  rclcpp::Time last_publish_time_;
};
}  // namespace workbench_mobile_base

#endif  // WORKBENCH_MOBILE_BASE__STEER_DRIVE_CONTROLLER_HPP__
