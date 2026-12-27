// ROS-free steer-drive kinematics and odometry (Issue #540).
#include "workbench_mobile_base/steer_drive_model.hpp"

#include <algorithm>
#include <cmath>
#include <limits>
#include <stdexcept>
#include <string>

namespace workbench_mobile_base
{
namespace
{
constexpr double kEps = 1e-12;
constexpr double kSpeedEps = 1e-9;
constexpr double kPivotEps = 1e-12;

bool finite(double value)
{
  return std::isfinite(value);
}

std::string degrees(double radians)
{
  return std::to_string(radians * 180.0 / 3.14159265358979323846);
}

void require(bool condition, const std::string & message)
{
  if (!condition) {
    throw std::invalid_argument(message);
  }
}

}  // namespace

double wrap_angle(double angle)
{
  const double two_pi = 2.0 * 3.14159265358979323846;
  double wrapped = std::fmod(angle + 3.14159265358979323846, two_pi);
  if (wrapped <= 0.0) {
    wrapped += two_pi;
  }
  return wrapped - 3.14159265358979323846;
}

const char * to_string(CommandStatus status)
{
  switch (status) {
    case CommandStatus::OK:
      return "ok";
    case CommandStatus::INVALID_COMMAND:
      return "invalid_command";
    case CommandStatus::LIMIT_EXCEEDED:
      return "limit_exceeded";
    case CommandStatus::STEER_LIMIT_EXCEEDED:
      return "steer_limit_exceeded";
  }
  return "unknown";
}

const char * to_string(OdomStatus status)
{
  switch (status) {
    case OdomStatus::OK:
      return "ok";
    case OdomStatus::MISSING_JOINT_STATE:
      return "missing_joint_state";
    case OdomStatus::STALE_JOINT_STATE:
      return "stale_joint_state";
    case OdomStatus::GEOMETRY_DEGENERATE:
      return "geometry_degenerate";
    case OdomStatus::INVALID_PERIOD:
      return "invalid_period";
  }
  return "unknown";
}

void validate_config(const Config & config)
{
  require(config.modules.size() >= 2, "at least two steer-drive modules are required");
  require(finite(config.wheel_radius) && config.wheel_radius > 0.0, "wheel_radius must be positive and finite");
  require(
    finite(config.steer_limit) && config.steer_limit > 0.0 &&
    config.steer_limit <= 3.14159265358979323846 + 1e-9,
    "steer_limit must be positive, finite and at most pi");
  require(
    finite(config.max_linear_mps) && config.max_linear_mps > 0.0,
    "max_linear_mps must be positive and finite");
  require(
    finite(config.max_angular_rps) && config.max_angular_rps > 0.0,
    "max_angular_rps must be positive and finite");
  require(
    finite(config.state_timeout_s) && config.state_timeout_s > 0.0,
    "state_timeout_s must be positive and finite");

  for (size_t i = 0; i < config.modules.size(); ++i) {
    const auto & module = config.modules[i];
    require(!module.name.empty(), "module " + std::to_string(i) + " has no name");
    require(!module.steer_joint.empty(), "module " + module.name + " has no steer joint");
    require(!module.drive_joint.empty(), "module " + module.name + " has no drive joint");
    require(
      finite(module.x) && finite(module.y),
      "module " + module.name + " has a non-finite position");
    for (size_t j = 0; j < i; ++j) {
      const auto & other = config.modules[j];
      require(other.name != module.name, "duplicate module name " + module.name);
      require(other.steer_joint != module.steer_joint, "duplicate steer joint " + module.steer_joint);
      require(other.drive_joint != module.drive_joint, "duplicate drive joint " + module.drive_joint);
      require(
        std::hypot(other.x - module.x, other.y - module.y) >= 1e-6,
        "modules " + other.name + " and " + module.name + " share a position; odometry would be degenerate");
    }
  }
}

SteerDriveModel::SteerDriveModel(Config config)
: config_(std::move(config))
{
  validate_config(config_);
}

CommandResult SteerDriveModel::command(
  const Twist & twist,
  const std::vector<double> & current_steering_positions) const
{
  CommandResult result;

  if (!finite(twist.linear_x) || !finite(twist.linear_y) || !finite(twist.angular_z)) {
    result.status = CommandStatus::INVALID_COMMAND;
    result.detail = "twist contains a non-finite field";
    return result;
  }
  if (current_steering_positions.size() != config_.modules.size()) {
    result.status = CommandStatus::INVALID_COMMAND;
    result.detail = "expected one current steering position per module";
    return result;
  }
  for (double position : current_steering_positions) {
    if (!finite(position)) {
      result.status = CommandStatus::INVALID_COMMAND;
      result.detail = "current steering position is not finite";
      return result;
    }
  }

  // The bound is on the body twist magnitude, so a diagonal command cannot
  // exceed the linear limit by splitting across x and y.
  const double body_speed = std::hypot(twist.linear_x, twist.linear_y);
  if (body_speed > config_.max_linear_mps + kEps) {
    result.status = CommandStatus::LIMIT_EXCEEDED;
    result.detail = "body speed " + std::to_string(body_speed) + " m/s exceeds category maximum " +
      std::to_string(config_.max_linear_mps) + " m/s";
    return result;
  }
  if (std::abs(twist.angular_z) > config_.max_angular_rps + kEps) {
    result.status = CommandStatus::LIMIT_EXCEEDED;
    result.detail = "angular rate " + std::to_string(std::abs(twist.angular_z)) + " rad/s exceeds maximum " +
      std::to_string(config_.max_angular_rps) + " rad/s";
    return result;
  }

  std::vector<ModuleCommand> commands;
  commands.reserve(config_.modules.size());
  for (size_t i = 0; i < config_.modules.size(); ++i) {
    const auto & module = config_.modules[i];
    const double current = current_steering_positions[i];

    // Contact point velocity of a rigid body at (x, y): v + omega x r.
    const double vx = twist.linear_x - twist.angular_z * module.y;
    const double vy = twist.linear_y + twist.angular_z * module.x;
    const double speed = std::hypot(vx, vy);

    ModuleCommand command;
    if (speed < kSpeedEps) {
      command.steering_position = wrap_angle(current);
      command.drive_velocity = 0.0;
      if (std::abs(command.steering_position) > config_.steer_limit + kEps) {
        result.status = CommandStatus::STEER_LIMIT_EXCEEDED;
        result.detail = "module " + module.name + " current steering " + degrees(command.steering_position) +
          " deg is outside steer_limit " + degrees(config_.steer_limit) + " deg";
        result.commands.clear();
        return result;
      }
      commands.push_back(command);
      continue;
    }

    // Two headings produce the same contact velocity: the wheel can point at
    // the velocity vector and roll forward, or point the other way and roll
    // backward. Both candidates are tried; the shorter rotation from the
    // measured steering angle wins. With steer_limit = pi both always fit.
    const double desired = std::atan2(vy, vx);
    struct Candidate
    {
      double steering;
      double drive_sign;
    };
    const Candidate candidates[2] = {
      {wrap_angle(desired), 1.0},
      {wrap_angle(desired + 3.14159265358979323846), -1.0},
    };
    bool found = false;
    double best_travel = 0.0;
    Candidate best{0.0, 1.0};
    for (const auto & candidate : candidates) {
      if (std::abs(candidate.steering) > config_.steer_limit + kEps) {
        continue;
      }
      const double travel = std::abs(wrap_angle(candidate.steering - current));
      if (!found || travel < best_travel - kEps) {
        found = true;
        best_travel = travel;
        best = candidate;
      }
    }
    if (!found) {
      result.status = CommandStatus::STEER_LIMIT_EXCEEDED;
      result.detail = "module " + module.name + " needs " + degrees(wrap_angle(desired)) + " deg (or " +
        degrees(wrap_angle(desired + 3.14159265358979323846)) + " deg reversed), outside steer_limit " +
        degrees(config_.steer_limit) + " deg";
      result.commands.clear();
      return result;
    }
    command.steering_position = best.steering;
    command.drive_velocity = best.drive_sign * speed / config_.wheel_radius;
    commands.push_back(command);
  }

  result.status = CommandStatus::OK;
  result.commands = std::move(commands);
  return result;
}

CommandResult SteerDriveModel::hold_steering(const std::vector<double> & current_steering_positions) const
{
  CommandResult result;
  if (current_steering_positions.size() != config_.modules.size()) {
    result.status = CommandStatus::INVALID_COMMAND;
    result.detail = "expected one current steering position per module";
    return result;
  }
  std::vector<ModuleCommand> commands;
  commands.reserve(config_.modules.size());
  for (size_t i = 0; i < config_.modules.size(); ++i) {
    if (!finite(current_steering_positions[i])) {
      result.status = CommandStatus::INVALID_COMMAND;
      result.detail = "current steering position is not finite";
      return result;
    }
    const double target = wrap_angle(current_steering_positions[i]);
    if (std::abs(target) > config_.steer_limit + kEps) {
      result.status = CommandStatus::STEER_LIMIT_EXCEEDED;
      result.detail = "module " + config_.modules[i].name + " current steering " + degrees(target) +
        " deg is outside steer_limit " + degrees(config_.steer_limit) + " deg";
      return result;
    }
    commands.push_back(ModuleCommand{target, 0.0});
  }
  result.status = CommandStatus::OK;
  result.commands = std::move(commands);
  return result;
}

OdometryState SteerDriveModel::integrate(const OdomSample & sample, double dt_s)
{
  OdometryState state;
  state.pose = pose_;

  auto stale = [&](OdomStatus status, const std::string & detail) {
      state.stale = true;
      state.status = status;
      state.detail = detail;
      state.linear_x = 0.0;
      state.linear_y = 0.0;
      state.angular_z = 0.0;
      return state;
    };

  if (!finite(dt_s) || dt_s < 0.0) {
    return stale(OdomStatus::INVALID_PERIOD, "integration period is not a non-negative finite number");
  }
  if (!finite(sample.now_s)) {
    return stale(OdomStatus::STALE_JOINT_STATE, "sample time is not finite");
  }
  const size_t expected = config_.modules.size();
  if (sample.modules.size() != expected) {
    return stale(
      OdomStatus::MISSING_JOINT_STATE,
      "expected " + std::to_string(expected) + " measured modules, got " +
      std::to_string(sample.modules.size()));
  }

  std::vector<const ModuleMeasurement *> matched(config_.modules.size(), nullptr);
  for (const auto & measurement : sample.modules) {
    bool known = false;
    for (size_t i = 0; i < config_.modules.size(); ++i) {
      const auto & module = config_.modules[i];
      if (measurement.steer_joint == module.steer_joint && measurement.drive_joint == module.drive_joint) {
        if (matched[i] != nullptr) {
          return stale(OdomStatus::MISSING_JOINT_STATE, "duplicate measurement for module " + module.name);
        }
        matched[i] = &measurement;
        known = true;
        break;
      }
    }
    if (!known) {
      return stale(
        OdomStatus::MISSING_JOINT_STATE,
        "measurement names an unknown joint pair (" + measurement.steer_joint + ", " +
        measurement.drive_joint + ")");
    }
  }

  double sum_x = 0.0;
  double sum_y = 0.0;
  double sum_xx_yy = 0.0;
  double sum_vx = 0.0;
  double sum_vy = 0.0;
  double sum_rhs_omega = 0.0;
  const double radius = config_.wheel_radius;
  for (size_t i = 0; i < config_.modules.size(); ++i) {
    const auto * measurement = matched[i];
    const auto & module = config_.modules[i];
    if (measurement == nullptr) {
      return stale(OdomStatus::MISSING_JOINT_STATE, "no measurement for module " + module.name);
    }
    if (!measurement->valid || !finite(measurement->steering_position) ||
      !finite(measurement->drive_velocity) || !finite(measurement->stamp_s))
    {
      return stale(
        OdomStatus::MISSING_JOINT_STATE,
        "module " + module.name + " measurement is invalid or non-finite");
    }
    const double age = sample.now_s - measurement->stamp_s;
    if (age < -1e-9) {
      return stale(
        OdomStatus::STALE_JOINT_STATE,
        "module " + module.name + " sample timestamp is ahead of the integration clock");
    }
    if (age > config_.state_timeout_s + 1e-9) {
      return stale(
        OdomStatus::STALE_JOINT_STATE,
        "module " + module.name + " sample is " + std::to_string(age) + " s old, exceeding state timeout " +
        std::to_string(config_.state_timeout_s) + " s");
    }

    // Measured joint state only: steering angle and drive angular velocity.
    const double vx = std::cos(measurement->steering_position) * measurement->drive_velocity * radius;
    const double vy = std::sin(measurement->steering_position) * measurement->drive_velocity * radius;
    const double x = module.x;
    const double y = module.y;
    sum_x += x;
    sum_y += y;
    sum_xx_yy += x * x + y * y;
    sum_vx += vx;
    sum_vy += vy;
    sum_rhs_omega += -y * vx + x * vy;
  }

  // Normal equations for u = [vx, vy, omega] from all module equations:
  //   vx - omega*y_i = v_ix
  //   vy + omega*x_i = v_iy
  const double n = static_cast<double>(config_.modules.size());
  double matrix[3][4] = {
    {n, 0.0, -sum_y, sum_vx},
    {0.0, n, sum_x, sum_vy},
    {-sum_y, sum_x, sum_xx_yy, sum_rhs_omega},
  };
  for (int column = 0; column < 3; ++column) {
    int pivot = column;
    for (int row = column + 1; row < 3; ++row) {
      if (std::abs(matrix[row][column]) > std::abs(matrix[pivot][column])) {
        pivot = row;
      }
    }
    if (std::abs(matrix[pivot][column]) < kPivotEps) {
      return stale(OdomStatus::GEOMETRY_DEGENERATE, "module geometry cannot resolve a 3-DOF body twist");
    }
    if (pivot != column) {
      for (int k = column; k < 4; ++k) {
        std::swap(matrix[pivot][k], matrix[column][k]);
      }
    }
    const double divisor = matrix[column][column];
    for (int k = column; k < 4; ++k) {
      matrix[column][k] /= divisor;
    }
    for (int row = 0; row < 3; ++row) {
      if (row == column) {
        continue;
      }
      const double factor = matrix[row][column];
      for (int k = column; k < 4; ++k) {
        matrix[row][k] -= factor * matrix[column][k];
      }
    }
  }
  const double vx = matrix[0][3];
  const double vy = matrix[1][3];
  const double omega = matrix[2][3];
  if (!finite(vx) || !finite(vy) || !finite(omega)) {
    return stale(OdomStatus::GEOMETRY_DEGENERATE, "measured state solved to a non-finite body twist");
  }

  if (dt_s > 0.0) {
    const double yaw_mid = pose_.yaw + 0.5 * omega * dt_s;
    pose_.x += (vx * std::cos(yaw_mid) - vy * std::sin(yaw_mid)) * dt_s;
    pose_.y += (vx * std::sin(yaw_mid) + vy * std::cos(yaw_mid)) * dt_s;
    pose_.yaw = wrap_angle(pose_.yaw + omega * dt_s);
  }
  state.pose = pose_;
  state.linear_x = vx;
  state.linear_y = vy;
  state.angular_z = omega;
  state.status = OdomStatus::OK;
  return state;
}

void SteerDriveModel::reset_odometry()
{
  pose_ = Pose2D{};
}

}  // namespace workbench_mobile_base
