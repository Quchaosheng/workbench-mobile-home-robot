// ROS-free steer-drive kinematics, command validation and wheel odometry
// (Issue #540).
//
// This header deliberately has no ROS dependency. The behaviour that has to be
// right before anything moves -- bounded Twist conversion, shorter-rotation
// steering, the steer-limit refusal, measured-state odometry and the stale
// sample path -- lives here so it can be compiled and tested with a C++ compiler
// alone. The ros2_control plugin in steer_drive_controller.cpp is a thin
// lifecycle/subscription shell around this class.
#ifndef WORKBENCH_MOBILE_BASE__STEER_DRIVE_MODEL_HPP_
#define WORKBENCH_MOBILE_BASE__STEER_DRIVE_MODEL_HPP_

#include <string>
#include <vector>

namespace workbench_mobile_base
{
/// Outcome of one body-twist conversion.
enum class CommandStatus
{
  OK,
  INVALID_COMMAND,
  LIMIT_EXCEEDED,
  STEER_LIMIT_EXCEEDED,
};

/// Outcome of one odometry integration step.
enum class OdomStatus
{
  OK,
  MISSING_JOINT_STATE,
  STALE_JOINT_STATE,
  GEOMETRY_DEGENERATE,
  INVALID_PERIOD,
};

/// One steer-drive module: its pose in the base frame and the joint names its
/// interfaces bind to. Coordinates are parameters, never source constants.
struct ModuleConfig
{
  std::string name;
  double x{0.0};  // metres, base_link x
  double y{0.0};  // metres, base_link y
  std::string steer_joint;
  std::string drive_joint;
};

struct Config
{
  std::vector<ModuleConfig> modules;
  double wheel_radius{0.070};
  /// Steering target magnitude limit in radians. The Revision D steering range
  /// is continuous 360 degrees, so the configured value is pi: every shorter
  /// rotation is reachable, and a tighter value makes an out-of-limit target a
  /// refusal rather than a clamp.
  double steer_limit{3.14159265358979323846};
  double max_linear_mps{1.2};
  double max_angular_rps{1.0};
  double state_timeout_s{0.2};
};

struct Twist
{
  double linear_x{0.0};
  double linear_y{0.0};
  double angular_z{0.0};
};

struct ModuleCommand
{
  double steering_position{0.0};  // rad, steering joint position command
  double drive_velocity{0.0};     // rad/s, drive joint velocity command
};

struct CommandResult
{
  CommandStatus status{CommandStatus::INVALID_COMMAND};
  /// Empty whenever status != OK. A refusal never returns a partially
  /// computed command, and calling again does not replay an earlier command:
  /// the model keeps no command cache.
  std::vector<ModuleCommand> commands;
  std::string detail;

  bool accepted() const { return status == CommandStatus::OK; }
};

/// Measured module state for one odometry sample. The odometry path consumes
/// these measured values only; it never sees a commanded twist.
struct ModuleMeasurement
{
  std::string steer_joint;
  std::string drive_joint;
  double steering_position{0.0};  // rad, measured steering joint position
  double drive_velocity{0.0};     // rad/s, measured drive joint velocity
  double stamp_s{0.0};            // seconds, when the sample was taken
  bool valid{false};
};

struct OdomSample
{
  std::vector<ModuleMeasurement> modules;
  double now_s{0.0};
};

struct Pose2D
{
  double x{0.0};
  double y{0.0};
  double yaw{0.0};  // rad, wrapped to (-pi, pi]
};

struct OdometryState
{
  Pose2D pose;
  double linear_x{0.0};   // m/s, body frame
  double linear_y{0.0};   // m/s, body frame
  double angular_z{0.0};  // rad/s
  bool stale{false};
  OdomStatus status{OdomStatus::OK};
  std::string detail;
};

/// Wrap an angle into (-pi, pi]. Exposed for tests and callers that report a
/// steering target.
double wrap_angle(double angle);

const char * to_string(CommandStatus status);
const char * to_string(OdomStatus status);

/// Validate a configuration, throwing std::invalid_argument with a deterministic
/// reason for the first violation. Called by the constructor and by the plugin
/// before it activates anything.
void validate_config(const Config & config);

class SteerDriveModel
{
public:
  /// Throws std::invalid_argument when the configuration is not usable.
  explicit SteerDriveModel(Config config);

  const Config & config() const { return config_; }

  /// Convert one bounded body twist into steering position and drive velocity
  /// commands for every configured module.
  ///
  /// * A non-finite field is refused with INVALID_COMMAND.
  /// * hypot(linear_x, linear_y) above max_linear_mps or |angular_z| above
  ///   max_angular_rps is refused with LIMIT_EXCEEDED; nothing is clamped.
  /// * Each module learns its heading along the shorter of the two rotations
  ///   (the wheel may reverse, so a target is never more than 90 degrees from
  ///   the measured steering angle). A target outside steer_limit is refused
  ///   with STEER_LIMIT_EXCEEDED; no alternative within the limit is
  ///   substituted.
  /// * current_steering_positions must have one finite entry per module.
  CommandResult command(
    const Twist & twist,
    const std::vector<double> & current_steering_positions) const;

  /// Build commands that make the base stop without moving the steering axes.
  /// Used when a command is refused or the controller deactivates.
  CommandResult hold_steering(const std::vector<double> & current_steering_positions) const;

  /// Integrate measured joint state into the odometry pose. A missing, invalid
  /// or stale sample marks the result stale and leaves the pose untouched; a
  /// zero twist is never integrated in its place. Commands are not consulted.
  OdometryState integrate(const OdomSample & sample, double dt_s);

  void reset_odometry();

private:
  Config config_;
  Pose2D pose_;
};

}  // namespace workbench_mobile_base

#endif  // WORKBENCH_MOBILE_BASE__STEER_DRIVE_MODEL_HPP__
