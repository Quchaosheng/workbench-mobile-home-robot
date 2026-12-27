// ros2_control chainable steer-drive controller (Issue #540).
#include "workbench_mobile_base/steer_drive_controller.hpp"

#include <algorithm>
#include <cmath>
#include <limits>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "hardware_interface/types/hardware_interface_type_values.hpp"
#include "pluginlib/class_list_macros.hpp"
#include "rclcpp_lifecycle/state.hpp"

namespace workbench_mobile_base
{
namespace
{
constexpr double kPi = 3.14159265358979323846;

bool finite(double value)
{
  return std::isfinite(value);
}

geometry_msgs::msg::Quaternion quaternion_from_yaw(double yaw)
{
  geometry_msgs::msg::Quaternion quaternion;
  quaternion.x = 0.0;
  quaternion.y = 0.0;
  quaternion.z = std::sin(0.5 * yaw);
  quaternion.w = std::cos(0.5 * yaw);
  return quaternion;
}
}  // namespace

controller_interface::InterfaceConfiguration SteerDriveController::command_interface_configuration() const
{
  controller_interface::InterfaceConfiguration configuration;
  configuration.type = controller_interface::interface_configuration_type::INDIVIDUAL;
  for (const auto & module : config_.modules) {
    configuration.names.push_back(module.steer_joint + "/" + hardware_interface::HW_IF_POSITION);
    configuration.names.push_back(module.drive_joint + "/" + hardware_interface::HW_IF_VELOCITY);
  }
  return configuration;
}

controller_interface::InterfaceConfiguration SteerDriveController::state_interface_configuration() const
{
  controller_interface::InterfaceConfiguration configuration;
  configuration.type = controller_interface::interface_configuration_type::INDIVIDUAL;
  for (const auto & module : config_.modules) {
    configuration.names.push_back(module.steer_joint + "/" + hardware_interface::HW_IF_POSITION);
    configuration.names.push_back(module.drive_joint + "/" + hardware_interface::HW_IF_VELOCITY);
  }
  return configuration;
}

bool SteerDriveController::read_parameters()
{
  const auto wheel_names =
    auto_declare<std::vector<std::string>>("wheels", std::vector<std::string>{});
  if (wheel_names.empty()) {
    RCLCPP_ERROR(
      get_node()->get_logger(),
      "steer_drive_controller needs a non-empty 'wheels' parameter list; refusing to start");
    return false;
  }

  Config config;
  config.wheel_radius = auto_declare<double>("wheel_radius", std::numeric_limits<double>::quiet_NaN());
  config.steer_limit = auto_declare<double>("steer_limit", std::numeric_limits<double>::quiet_NaN());
  config.max_linear_mps =
    auto_declare<double>("max_linear_mps", std::numeric_limits<double>::quiet_NaN());
  config.max_angular_rps =
    auto_declare<double>("max_angular_rps", std::numeric_limits<double>::quiet_NaN());
  config.state_timeout_s =
    auto_declare<double>("state_timeout_s", std::numeric_limits<double>::quiet_NaN());

  // Geometry and joint names are parameters, never source coordinates. A
  // missing value stays NaN/empty and fails validation below instead of
  // defaulting to a plausible-looking corner.
  for (const auto & name : wheel_names) {
    if (name.empty()) {
      RCLCPP_ERROR(get_node()->get_logger(), "steer_drive_controller 'wheels' contains an empty name");
      return false;
    }
    ModuleConfig module;
    module.name = name;
    module.x = auto_declare<double>(
      "wheels." + name + ".x", std::numeric_limits<double>::quiet_NaN());
    module.y = auto_declare<double>(
      "wheels." + name + ".y", std::numeric_limits<double>::quiet_NaN());
    module.steer_joint = auto_declare<std::string>("wheels." + name + ".steer_joint", "");
    module.drive_joint = auto_declare<std::string>("wheels." + name + ".drive_joint", "");
    config.modules.push_back(std::move(module));
  }

  odom_frame_ = auto_declare<std::string>("odom_frame", "odom");
  base_frame_ = auto_declare<std::string>("base_frame", "base_footprint");
  cmd_vel_topic_ = auto_declare<std::string>("cmd_vel_topic", "/cmd_vel");
  odom_topic_ = auto_declare<std::string>("odom_topic", "/odom");
  publish_rate_hz_ = auto_declare<double>("publish_rate", 50.0);
  cmd_vel_timeout_s_ = auto_declare<double>("cmd_vel_timeout_s", 0.5);

  try {
    validate_config(config);
  } catch (const std::exception & error) {
    RCLCPP_ERROR(
      get_node()->get_logger(), "steer_drive_controller configuration is unusable: %s", error.what());
    return false;
  }
  if (odom_frame_.empty() || base_frame_.empty()) {
    RCLCPP_ERROR(get_node()->get_logger(), "odom_frame and base_frame must not be empty");
    return false;
  }
  if (odom_frame_ == base_frame_) {
    RCLCPP_ERROR(
      get_node()->get_logger(), "odom_frame and base_frame are both '%s'; a transform needs two frames",
      odom_frame_.c_str());
    return false;
  }
  if (!finite(publish_rate_hz_) || publish_rate_hz_ <= 0.0) {
    RCLCPP_ERROR(get_node()->get_logger(), "publish_rate must be a positive finite number");
    return false;
  }
  if (!finite(cmd_vel_timeout_s_) || cmd_vel_timeout_s_ <= 0.0) {
    RCLCPP_ERROR(get_node()->get_logger(), "cmd_vel_timeout_s must be a positive finite number");
    return false;
  }

  config_ = std::move(config);
  model_.emplace(config_);
  return true;
}

controller_interface::CallbackReturn SteerDriveController::on_init()
{
  try {
    if (!read_parameters()) {
      return controller_interface::CallbackReturn::ERROR;
    }
  } catch (const std::exception & error) {
    RCLCPP_ERROR(
      get_node()->get_logger(), "steer_drive_controller failed to read parameters: %s", error.what());
    return controller_interface::CallbackReturn::ERROR;
  }
  return controller_interface::CallbackReturn::SUCCESS;
}

void SteerDriveController::reset_command_references()
{
  // NaN means "no reference yet"; the first update refuses it and holds a safe
  // stop rather than commanding from an uninitialised value.
  reference_interfaces_.assign(3, std::numeric_limits<double>::quiet_NaN());
}

controller_interface::CallbackReturn SteerDriveController::on_configure(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  if (!model_) {
    RCLCPP_ERROR(get_node()->get_logger(), "on_configure called without a valid model");
    return controller_interface::CallbackReturn::ERROR;
  }
  reset_command_references();

  cmd_vel_subscription_ = get_node()->create_subscription<geometry_msgs::msg::Twist>(
    cmd_vel_topic_, rclcpp::QoS(10),
    [this](const geometry_msgs::msg::Twist::SharedPtr message) {
      CommandMessage received;
      received.twist = *message;
      received.stamp_s = get_node()->now().seconds();
      received_command_.try_set(received);
    });

  auto odometry_publisher =
    get_node()->create_publisher<nav_msgs::msg::Odometry>(odom_topic_, rclcpp::QoS(10));
  odometry_publisher_ =
    std::make_shared<realtime_tools::RealtimePublisher<nav_msgs::msg::Odometry>>(odometry_publisher);
  transform_broadcaster_ = std::make_shared<tf2_ros::TransformBroadcaster>(get_node());
  have_published_ = false;
  model_->reset_odometry();
  // Prime the command box with a stale zero so a fresh activation does not wait
  // on "never received" before deciding to hold still.
  received_command_.set(CommandMessage{});
  return controller_interface::CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn SteerDriveController::on_activate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  if (!model_) {
    return controller_interface::CallbackReturn::ERROR;
  }
  subscriber_active_ = !is_in_chained_mode();
  have_published_ = false;
  model_->reset_odometry();
  reset_command_references();
  return controller_interface::CallbackReturn::SUCCESS;
}

bool SteerDriveController::write_stop(const std::vector<double> & current_steering)
{
  if (command_interfaces_.size() != 2 * config_.modules.size()) {
    RCLCPP_ERROR(
      get_node()->get_logger(), "expected %zu command interfaces, have %zu",
      2 * config_.modules.size(), command_interfaces_.size());
    return false;
  }
  for (size_t i = 0; i < config_.modules.size(); ++i) {
    double steering = 0.0;
    if (i < current_steering.size() && finite(current_steering[i])) {
      steering = wrap_angle(current_steering[i]);
    } else {
      const double held =
        command_interfaces_[2 * i].get_optional().value_or(std::numeric_limits<double>::quiet_NaN());
      steering = finite(held) ? held : 0.0;
    }
    if (!command_interfaces_[2 * i].set_value(steering)) {
      RCLCPP_ERROR(
        get_node()->get_logger(), "failed to hold steering for %s", config_.modules[i].name.c_str());
      return false;
    }
    if (!command_interfaces_[2 * i + 1].set_value(0.0)) {
      RCLCPP_ERROR(
        get_node()->get_logger(), "failed to zero drive velocity for %s",
        config_.modules[i].name.c_str());
      return false;
    }
  }
  return true;
}

bool SteerDriveController::write_commands(const std::vector<ModuleCommand> & commands)
{
  if (commands.size() != config_.modules.size() ||
    command_interfaces_.size() != 2 * config_.modules.size())
  {
    RCLCPP_ERROR(get_node()->get_logger(), "command vector does not match the configured modules");
    return false;
  }
  for (size_t i = 0; i < config_.modules.size(); ++i) {
    if (!command_interfaces_[2 * i].set_value(commands[i].steering_position)) {
      RCLCPP_ERROR(
        get_node()->get_logger(), "failed to write steering for %s", config_.modules[i].name.c_str());
      return false;
    }
    if (!command_interfaces_[2 * i + 1].set_value(commands[i].drive_velocity)) {
      RCLCPP_ERROR(
        get_node()->get_logger(), "failed to write drive velocity for %s",
        config_.modules[i].name.c_str());
      return false;
    }
  }
  return true;
}

controller_interface::CallbackReturn SteerDriveController::on_deactivate(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  subscriber_active_ = false;
  std::vector<double> current_steering(config_.modules.size(),
    std::numeric_limits<double>::quiet_NaN());
  if (state_interfaces_.size() == 2 * config_.modules.size()) {
    for (size_t i = 0; i < config_.modules.size(); ++i) {
      current_steering[i] =
        state_interfaces_[2 * i].get_optional().value_or(std::numeric_limits<double>::quiet_NaN());
    }
  }
  write_stop(current_steering);
  return controller_interface::CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn SteerDriveController::on_cleanup(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  subscriber_active_ = false;
  cmd_vel_subscription_.reset();
  odometry_publisher_.reset();
  transform_broadcaster_.reset();
  model_.reset();
  return controller_interface::CallbackReturn::SUCCESS;
}

controller_interface::CallbackReturn SteerDriveController::on_error(
  const rclcpp_lifecycle::State & /*previous_state*/)
{
  subscriber_active_ = false;
  RCLCPP_ERROR(get_node()->get_logger(), "steer_drive_controller entered the error state");
  return controller_interface::CallbackReturn::SUCCESS;
}

bool SteerDriveController::on_set_chained_mode(bool chained_mode)
{
  // In chained mode the reference interfaces are driven by the preceding
  // controller, so the external /cmd_vel subscriber must not compete with it.
  subscriber_active_ = !chained_mode;
  return true;
}

std::vector<hardware_interface::CommandInterface::SharedPtr>
SteerDriveController::on_export_reference_interfaces_list()
{
  if (reference_interfaces_.size() != 3) {
    reference_interfaces_.assign(3, std::numeric_limits<double>::quiet_NaN());
  }
  const std::string prefix = get_node()->get_name();
  return {
    std::make_shared<hardware_interface::CommandInterface>(
      prefix, "linear/x", &reference_interfaces_[0]),
    std::make_shared<hardware_interface::CommandInterface>(
      prefix, "linear/y", &reference_interfaces_[1]),
    std::make_shared<hardware_interface::CommandInterface>(
      prefix, "angular/z", &reference_interfaces_[2]),
  };
}

std::vector<hardware_interface::StateInterface::SharedPtr>
SteerDriveController::on_export_state_interfaces_list()
{
  return {};
}

controller_interface::return_type SteerDriveController::update_reference_from_subscribers(
  const rclcpp::Time & time, const rclcpp::Duration & /*period*/)
{
  if (is_in_chained_mode() || !subscriber_active_) {
    return controller_interface::return_type::OK;
  }
  if (reference_interfaces_.size() != 3) {
    reset_command_references();
  }
  geometry_msgs::msg::Twist twist;  // zero twist until a fresh command arrives
  const auto received = received_command_.try_get();
  if (received.has_value()) {
    const double age = time.seconds() - received->stamp_s;
    if (age >= -1e-9 && age <= cmd_vel_timeout_s_ + 1e-9) {
      twist = received->twist;
    }
  }
  reference_interfaces_[0] = twist.linear.x;
  reference_interfaces_[1] = twist.linear.y;
  reference_interfaces_[2] = twist.angular.z;
  return controller_interface::return_type::OK;
}

controller_interface::return_type SteerDriveController::update_and_write_commands(
  const rclcpp::Time & time, const rclcpp::Duration & period)
{
  if (!model_) {
    return controller_interface::return_type::ERROR;
  }
  const auto & modules = config_.modules;
  const bool states_usable = state_interfaces_.size() == 2 * modules.size();
  std::vector<double> current_steering(modules.size(), std::numeric_limits<double>::quiet_NaN());
  OdomSample sample;
  sample.now_s = time.seconds();
  sample.modules.reserve(modules.size());
  bool all_states_finite = states_usable;
  if (states_usable) {
    for (size_t i = 0; i < modules.size(); ++i) {
      const double steering =
        state_interfaces_[2 * i].get_optional().value_or(std::numeric_limits<double>::quiet_NaN());
      const double drive =
        state_interfaces_[2 * i + 1].get_optional().value_or(std::numeric_limits<double>::quiet_NaN());
      current_steering[i] = steering;
      ModuleMeasurement measurement;
      measurement.steer_joint = modules[i].steer_joint;
      measurement.drive_joint = modules[i].drive_joint;
      measurement.steering_position = steering;
      measurement.drive_velocity = drive;
      measurement.stamp_s = sample.now_s;
      measurement.valid = finite(steering) && finite(drive);
      if (!measurement.valid) {
        all_states_finite = false;
      }
      sample.modules.push_back(measurement);
    }
  }

  // Odometry integrates measured state only. A stale result leaves the pose
  // untouched and publishes zero twist; it never integrates a zero twist in
  // place of missing data.
  const auto odometry = model_->integrate(sample, period.seconds());
  if (odometry.stale) {
    RCLCPP_WARN_THROTTLE(
      get_node()->get_logger(), *get_node()->get_clock(), 1000,
      "steer-drive odometry is stale (%s): %s",
      to_string(odometry.status), odometry.detail.c_str());
  }
  publish_odometry(time, odometry);

  if (!all_states_finite) {
    RCLCPP_WARN_THROTTLE(
      get_node()->get_logger(), *get_node()->get_clock(), 1000,
      "steer-drive joint state is missing or non-finite; holding zero drive velocity");
    write_stop(current_steering);
    return controller_interface::return_type::OK;
  }

  const Twist twist{
    reference_interfaces_.size() > 0 ? reference_interfaces_[0] : 0.0,
    reference_interfaces_.size() > 1 ? reference_interfaces_[1] : 0.0,
    reference_interfaces_.size() > 2 ? reference_interfaces_[2] : 0.0,
  };
  const auto result = model_->command(twist, current_steering);
  if (!result.accepted()) {
    // Refused: stop the drive and hold steering at the measured angle. The last
    // accepted command is not replayed; the next tick converts whatever
    // reference is current then.
    RCLCPP_WARN_THROTTLE(
      get_node()->get_logger(), *get_node()->get_clock(), 1000,
      "steer-drive command refused (%s): %s", to_string(result.status), result.detail.c_str());
    if (!write_stop(current_steering)) {
      return controller_interface::return_type::ERROR;
    }
    return controller_interface::return_type::OK;
  }
  if (!write_commands(result.commands)) {
    return controller_interface::return_type::ERROR;
  }
  return controller_interface::return_type::OK;
}

void SteerDriveController::publish_odometry(
  const rclcpp::Time & time, const OdometryState & state)
{
  if (!odometry_publisher_) {
    return;
  }
  const double period = 1.0 / publish_rate_hz_;
  if (have_published_ && (time - last_publish_time_).seconds() < period - 1e-9) {
    return;
  }
  have_published_ = true;
  last_publish_time_ = time;

  nav_msgs::msg::Odometry message;
  message.header.stamp = time;
  message.header.frame_id = odom_frame_;
  message.child_frame_id = base_frame_;
  message.pose.pose.position.x = state.pose.x;
  message.pose.pose.position.y = state.pose.y;
  message.pose.pose.position.z = 0.0;
  message.pose.pose.orientation = quaternion_from_yaw(state.pose.yaw);
  message.twist.twist.linear.x = state.linear_x;
  message.twist.twist.linear.y = state.linear_y;
  message.twist.twist.angular.z = state.angular_z;
  // Modelled covariance, not a measured error estimate: x, y and yaw are the
  // integrated quantities; z, roll and pitch are unobserved and reported large.
  message.pose.covariance = {
    1e-4, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 1e-4, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 1e6, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 1e6, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 1e6, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 1e-4,
  };
  message.twist.covariance = {
    1e-4, 0.0, 0.0, 0.0, 0.0, 0.0,
    0.0, 1e-4, 0.0, 0.0, 0.0, 0.0,
    0.0, 0.0, 1e6, 0.0, 0.0, 0.0,
    0.0, 0.0, 0.0, 1e6, 0.0, 0.0,
    0.0, 0.0, 0.0, 0.0, 1e6, 0.0,
    0.0, 0.0, 0.0, 0.0, 0.0, 1e-4,
  };

  if (odometry_publisher_->trylock()) {
    odometry_publisher_->msg_ = message;
    odometry_publisher_->unlockAndPublish();
  }

  if (transform_broadcaster_) {
    geometry_msgs::msg::TransformStamped transform;
    transform.header.stamp = time;
    transform.header.frame_id = odom_frame_;
    transform.child_frame_id = base_frame_;
    transform.transform.translation.x = state.pose.x;
    transform.transform.translation.y = state.pose.y;
    transform.transform.translation.z = 0.0;
    transform.transform.rotation = message.pose.pose.orientation;
    transform_broadcaster_->sendTransform(transform);
  }
}

}  // namespace workbench_mobile_base

PLUGINLIB_EXPORT_CLASS(
  workbench_mobile_base::SteerDriveController,
  controller_interface::ChainableControllerInterface)
