// ROS-free contract tests for the steer-drive model (Issue #540).
#include "workbench_mobile_base/steer_drive_model.hpp"

#include <gtest/gtest.h>

#include <cmath>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

using workbench_mobile_base::CommandStatus;
using workbench_mobile_base::Config;
using workbench_mobile_base::ModuleCommand;
using workbench_mobile_base::ModuleConfig;
using workbench_mobile_base::ModuleMeasurement;
using workbench_mobile_base::OdomSample;
using workbench_mobile_base::OdomStatus;
using workbench_mobile_base::SteerDriveModel;
using workbench_mobile_base::Twist;
using workbench_mobile_base::wrap_angle;

namespace
{
constexpr double kPi = 3.14159265358979323846;

double rad(double degrees)
{
  return degrees * kPi / 180.0;
}

// Geometry mirrors robot/description/revision_d/revision_d.urdf.xacro and
// hardware/mechanical/design-spec.json: track 460 mm on x, wheelbase 390 mm on
// y, wheel diameter 140 mm, steering continuous 360 degrees.
Config make_config()
{
  Config config;
  config.modules = {
    {"drive_module_front_left", -0.23, -0.195, "drive_module_front_left_steering_joint",
      "drive_module_front_left_drive_joint"},
    {"drive_module_front_right", 0.23, -0.195, "drive_module_front_right_steering_joint",
      "drive_module_front_right_drive_joint"},
    {"drive_module_rear_left", -0.23, 0.195, "drive_module_rear_left_steering_joint",
      "drive_module_rear_left_drive_joint"},
    {"drive_module_rear_right", 0.23, 0.195, "drive_module_rear_right_steering_joint",
      "drive_module_rear_right_drive_joint"},
  };
  config.wheel_radius = 0.070;
  config.steer_limit = kPi;
  config.max_linear_mps = 1.2;
  config.max_angular_rps = 1.0;
  config.state_timeout_s = 0.2;
  return config;
}

std::vector<double> zeros(size_t count)
{
  return std::vector<double>(count, 0.0);
}

// Every commanded wheel must carry exactly the contact velocity the body twist
// specifies at that module position. This is the per-wheel agreement check.
void expect_wheels_agree(
  const SteerDriveModel & model,
  const Twist & twist,
  const std::vector<ModuleCommand> & commands)
{
  ASSERT_EQ(commands.size(), model.config().modules.size());
  for (size_t i = 0; i < commands.size(); ++i) {
    const auto & module = model.config().modules[i];
    const double vx =
      std::cos(commands[i].steering_position) * commands[i].drive_velocity * model.config().wheel_radius;
    const double vy =
      std::sin(commands[i].steering_position) * commands[i].drive_velocity * model.config().wheel_radius;
    EXPECT_NEAR(vx, twist.linear_x - twist.angular_z * module.y, 1e-9) << module.name;
    EXPECT_NEAR(vy, twist.linear_y + twist.angular_z * module.x, 1e-9) << module.name;
  }
}

ModuleMeasurement measured(
  const Config & config,
  size_t index,
  double steering,
  double drive,
  double stamp = 0.0,
  bool valid = true)
{
  const auto & module = config.modules[index];
  return ModuleMeasurement{module.steer_joint, module.drive_joint, steering, drive, stamp, valid};
}

OdomSample sample_with(
  const Config & config,
  const std::vector<double> & steering,
  const std::vector<double> & drive,
  double stamp = 0.0,
  double now = 0.0)
{
  OdomSample sample;
  sample.now_s = now;
  for (size_t i = 0; i < config.modules.size(); ++i) {
    sample.modules.push_back(measured(config, i, steering[i], drive[i], stamp));
  }
  return sample;
}
}  // namespace

// --------------------------------------------------------------- configuration

TEST(ConfigValidation, refuses_unusable_configurations)
{
  auto bad = make_config();
  bad.modules.clear();
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.modules.resize(1);
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.wheel_radius = 0.0;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.wheel_radius = std::numeric_limits<double>::quiet_NaN();
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.steer_limit = 0.0;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.steer_limit = kPi + 0.1;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.max_linear_mps = 0.0;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.max_angular_rps = -1.0;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.state_timeout_s = 0.0;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.modules[0].x = std::numeric_limits<double>::infinity();
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.modules[1].name = bad.modules[0].name;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.modules[1].steer_joint = bad.modules[0].steer_joint;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);

  bad = make_config();
  bad.modules[1].x = bad.modules[0].x;
  bad.modules[1].y = bad.modules[0].y;
  EXPECT_THROW(SteerDriveModel{bad}, std::invalid_argument);
}

TEST(AngleWrap, wraps_to_half_open_interval)
{
  EXPECT_DOUBLE_EQ(wrap_angle(0.0), 0.0);
  EXPECT_DOUBLE_EQ(wrap_angle(kPi), kPi);
  EXPECT_DOUBLE_EQ(wrap_angle(-kPi), kPi);
  EXPECT_DOUBLE_EQ(wrap_angle(1.5 * kPi), -0.5 * kPi);
  EXPECT_DOUBLE_EQ(wrap_angle(-1.5 * kPi), 0.5 * kPi);
  EXPECT_NEAR(wrap_angle(rad(170.0)), rad(170.0), 1e-12);
  EXPECT_NEAR(wrap_angle(rad(-190.0)), rad(170.0), 1e-12);
}

// ------------------------------------------------------------- command mapping

TEST(CommandMapping, straight_drive_points_every_wheel_forward)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const Twist twist{1.0, 0.0, 0.0};
  const auto result = model.command(twist, zeros(4));
  ASSERT_TRUE(result.accepted()) << result.detail;
  ASSERT_EQ(result.commands.size(), 4u);
  for (const auto & command : result.commands) {
    EXPECT_NEAR(command.steering_position, 0.0, 1e-12);
    EXPECT_NEAR(command.drive_velocity, 1.0 / config.wheel_radius, 1e-9);
  }
  expect_wheels_agree(model, twist, result.commands);
}

TEST(CommandMapping, lateral_drive_steers_every_wheel_ninety_degrees)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const Twist twist{0.0, 0.5, 0.0};
  const auto result = model.command(twist, zeros(4));
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (const auto & command : result.commands) {
    EXPECT_NEAR(command.steering_position, 0.5 * kPi, 1e-12);
    EXPECT_NEAR(command.drive_velocity, 0.5 / config.wheel_radius, 1e-9);
  }
  expect_wheels_agree(model, twist, result.commands);
}

TEST(CommandMapping, diagonal_drive_uses_the_resultant_heading_and_speed)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const Twist twist{0.8, 0.6, 0.0};
  const auto result = model.command(twist, zeros(4));
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (const auto & command : result.commands) {
    EXPECT_NEAR(command.steering_position, std::atan2(0.6, 0.8), 1e-12);
    EXPECT_NEAR(command.drive_velocity, 1.0 / config.wheel_radius, 1e-9);
  }
  expect_wheels_agree(model, twist, result.commands);
}

TEST(CommandMapping, rotate_in_place_steers_each_module_tangentially)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const Twist twist{0.0, 0.0, 1.0};
  const auto result = model.command(twist, zeros(4));
  ASSERT_TRUE(result.accepted()) << result.detail;
  EXPECT_EQ(std::string(to_string(result.status)), "ok");
  for (size_t i = 0; i < result.commands.size(); ++i) {
    const auto & module = config.modules[i];
    const double expected_speed = std::hypot(module.x, module.y);
    // Rotation contact velocity is (-y, x). From steering zero the controller
    // picks the shorter of that heading and its reverse, so rear modules flip
    // the wheel rather than swinging 130 degrees.
    const double forward = wrap_angle(std::atan2(module.x, -module.y));
    const double reversed = wrap_angle(forward + kPi);
    const bool use_forward = std::abs(wrap_angle(forward)) <= std::abs(wrap_angle(reversed));
    const double expected_steer = use_forward ? forward : reversed;
    EXPECT_NEAR(result.commands[i].steering_position, expected_steer, 1e-12) << module.name;
    EXPECT_NEAR(
      std::abs(result.commands[i].drive_velocity), expected_speed / config.wheel_radius, 1e-9)
      << module.name;
    EXPECT_EQ(result.commands[i].drive_velocity > 0.0, use_forward) << module.name;
  }
  expect_wheels_agree(model, twist, result.commands);
}

TEST(CommandMapping, pure_translation_keeps_steering_zero_when_already_aligned)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const Twist twist{1.2, 0.0, 0.0};
  const auto result = model.command(twist, zeros(4));
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (const auto & command : result.commands) {
    EXPECT_NEAR(command.steering_position, 0.0, 1e-12);
  }
}

// -------------------------------------------------------- shorter rotation rule

TEST(ShorterRotation, reverses_the_wheel_when_that_is_closer)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const double heading = rad(100.0);
  const Twist twist{std::cos(heading), std::sin(heading), 0.0};
  const auto result = model.command(twist, zeros(4));
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (const auto & command : result.commands) {
    // Heading 100 deg from steering 0: forward is +100 deg, reversed is -80 deg.
    EXPECT_NEAR(command.steering_position, rad(-80.0), 1e-12);
    EXPECT_LT(command.drive_velocity, 0.0);
    EXPECT_GT(
      std::abs(wrap_angle(command.steering_position - 0.0)),
      0.0);
    EXPECT_LT(std::abs(command.steering_position), 0.5 * kPi + 1e-12);
  }
  expect_wheels_agree(model, twist, result.commands);
}

TEST(ShorterRotation, takes_the_five_degree_move_not_the_long_way_round)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const double heading = rad(170.0);
  const Twist twist{std::cos(heading), std::sin(heading), 0.0};
  const std::vector<double> current(4, rad(175.0));
  const auto result = model.command(twist, current);
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (const auto & command : result.commands) {
    EXPECT_NEAR(command.steering_position, heading, 1e-12);
    EXPECT_GT(command.drive_velocity, 0.0);
    EXPECT_NEAR(std::abs(wrap_angle(command.steering_position - rad(175.0))), rad(5.0), 1e-9);
  }
  expect_wheels_agree(model, twist, result.commands);
}

TEST(ShorterRotation, reaches_170_from_minus_175_the_short_way)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const double heading = rad(170.0);
  const Twist twist{std::cos(heading), std::sin(heading), 0.0};
  const std::vector<double> current(4, rad(-175.0));
  const auto result = model.command(twist, current);
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (const auto & command : result.commands) {
    EXPECT_NEAR(command.steering_position, heading, 1e-12);
    EXPECT_NEAR(std::abs(wrap_angle(command.steering_position - rad(-175.0))), rad(15.0), 1e-9);
  }
}

TEST(ShorterRotation, zero_twist_holds_current_steering)
{
  const auto config = make_config();
  const SteerDriveModel model(config);
  const std::vector<double> current = {0.3, -0.4, 0.5, -0.6};
  const auto result = model.command(Twist{0.0, 0.0, 0.0}, current);
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (size_t i = 0; i < result.commands.size(); ++i) {
    EXPECT_NEAR(result.commands[i].steering_position, current[i], 1e-12);
    EXPECT_DOUBLE_EQ(result.commands[i].drive_velocity, 0.0);
  }
}

// ------------------------------------------------------------------ refusals

TEST(Refusals, non_finite_twist_fields_are_invalid_command)
{
  const SteerDriveModel model(make_config());
  const double nan = std::numeric_limits<double>::quiet_NaN();
  const double inf = std::numeric_limits<double>::infinity();
  for (const Twist & twist : {Twist{nan, 0.0, 0.0}, Twist{0.0, inf, 0.0}, Twist{0.0, 0.0, nan}}) {
    const auto result = model.command(twist, zeros(4));
    EXPECT_EQ(result.status, CommandStatus::INVALID_COMMAND);
    EXPECT_TRUE(result.commands.empty());
    EXPECT_FALSE(result.accepted());
    EXPECT_FALSE(result.detail.empty());
  }
}

TEST(Refusals, unusable_current_steering_is_invalid_command)
{
  const SteerDriveModel model(make_config());
  const Twist twist{0.5, 0.0, 0.0};
  auto result = model.command(twist, zeros(3));
  EXPECT_EQ(result.status, CommandStatus::INVALID_COMMAND);
  EXPECT_TRUE(result.commands.empty());

  auto current = zeros(4);
  current[2] = std::numeric_limits<double>::quiet_NaN();
  result = model.command(twist, current);
  EXPECT_EQ(result.status, CommandStatus::INVALID_COMMAND);
  EXPECT_TRUE(result.commands.empty());
}

TEST(Refusals, speed_above_the_bound_is_refused_not_clamped)
{
  const SteerDriveModel model(make_config());
  auto result = model.command(Twist{1.2001, 0.0, 0.0}, zeros(4));
  EXPECT_EQ(result.status, CommandStatus::LIMIT_EXCEEDED);
  EXPECT_TRUE(result.commands.empty());
  EXPECT_NE(std::string(to_string(result.status)), "ok");

  // Diagonal commands are bounded by magnitude, not component-wise.
  result = model.command(Twist{1.0, 0.8, 0.0}, zeros(4));
  EXPECT_EQ(result.status, CommandStatus::LIMIT_EXCEEDED);
  EXPECT_TRUE(result.commands.empty());

  // The boundary itself is allowed.
  result = model.command(Twist{1.2, 0.0, 0.0}, zeros(4));
  EXPECT_TRUE(result.accepted()) << result.detail;
}

TEST(Refusals, angular_rate_above_the_bound_is_refused_not_clamped)
{
  const SteerDriveModel model(make_config());
  auto result = model.command(Twist{0.0, 0.0, 1.01}, zeros(4));
  EXPECT_EQ(result.status, CommandStatus::LIMIT_EXCEEDED);
  EXPECT_TRUE(result.commands.empty());

  result = model.command(Twist{0.0, 0.0, -1.0001}, zeros(4));
  EXPECT_EQ(result.status, CommandStatus::LIMIT_EXCEEDED);
  EXPECT_TRUE(result.commands.empty());

  result = model.command(Twist{0.0, 0.0, 1.0}, zeros(4));
  EXPECT_TRUE(result.accepted()) << result.detail;
}

TEST(Refusals, steering_target_outside_the_limit_is_refused_not_clamped)
{
  auto config = make_config();
  config.steer_limit = 1.0;
  const SteerDriveModel model(config);
  const Twist lateral{0.0, 0.5, 0.0};
  const auto result = model.command(lateral, zeros(4));
  EXPECT_EQ(result.status, CommandStatus::STEER_LIMIT_EXCEEDED);
  EXPECT_TRUE(result.commands.empty());
  EXPECT_NE(result.detail.find("steer_limit"), std::string::npos);
  EXPECT_NE(result.detail.find("drive_module_front_left"), std::string::npos);

  // Inside the tighter limit the same steering works.
  const double heading = 0.5;
  const auto inside = model.command(Twist{std::cos(heading), std::sin(heading), 0.0}, zeros(4));
  EXPECT_TRUE(inside.accepted()) << inside.detail;
}

TEST(Refusals, a_refusal_does_not_replay_the_last_accepted_command)
{
  const SteerDriveModel model(make_config());
  const auto good = model.command(Twist{1.0, 0.0, 0.0}, zeros(4));
  ASSERT_TRUE(good.accepted());
  const auto bad = model.command(Twist{5.0, 0.0, 0.0}, zeros(4));
  EXPECT_EQ(bad.status, CommandStatus::LIMIT_EXCEEDED);
  EXPECT_TRUE(bad.commands.empty());
  const auto again = model.command(Twist{5.0, 0.0, 0.0}, zeros(4));
  EXPECT_EQ(again.status, CommandStatus::LIMIT_EXCEEDED);
  EXPECT_TRUE(again.commands.empty());
}

TEST(HoldSteering, keeps_the_measured_angle_and_zeroes_drive)
{
  const SteerDriveModel model(make_config());
  const std::vector<double> current = {0.2, -0.3, 0.4, -0.5};
  const auto result = model.hold_steering(current);
  ASSERT_TRUE(result.accepted()) << result.detail;
  for (size_t i = 0; i < result.commands.size(); ++i) {
    EXPECT_NEAR(result.commands[i].steering_position, current[i], 1e-12);
    EXPECT_DOUBLE_EQ(result.commands[i].drive_velocity, 0.0);
  }
  EXPECT_EQ(model.hold_steering(zeros(3)).status, CommandStatus::INVALID_COMMAND);
}

TEST(HoldSteering, refuses_a_current_angle_beyond_a_tighter_limit)
{
  auto config = make_config();
  config.steer_limit = 1.0;
  const SteerDriveModel model(config);
  const auto result = model.hold_steering({2.0, 0.0, 0.0, 0.0});
  EXPECT_EQ(result.status, CommandStatus::STEER_LIMIT_EXCEEDED);
  EXPECT_TRUE(result.commands.empty());
}

// ------------------------------------------------------------------- odometry

TEST(Odometry, integrates_measured_straight_drive)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const double speed = 1.0;
  const auto sample = sample_with(
    config, zeros(4), std::vector<double>(4, speed / config.wheel_radius));
  const auto state = model.integrate(sample, 1.0);
  ASSERT_EQ(state.status, OdomStatus::OK) << state.detail;
  EXPECT_FALSE(state.stale);
  EXPECT_NEAR(state.linear_x, speed, 1e-9);
  EXPECT_NEAR(state.linear_y, 0.0, 1e-9);
  EXPECT_NEAR(state.angular_z, 0.0, 1e-9);
  EXPECT_NEAR(state.pose.x, speed, 1e-9);
  EXPECT_NEAR(state.pose.y, 0.0, 1e-9);
  EXPECT_NEAR(state.pose.yaw, 0.0, 1e-9);
}

TEST(Odometry, integrates_measured_lateral_drive)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const double speed = 0.4;
  const std::vector<double> steer(4, 0.5 * kPi);
  const std::vector<double> drive(4, speed / config.wheel_radius);
  const auto state = model.integrate(sample_with(config, steer, drive), 0.5);
  ASSERT_EQ(state.status, OdomStatus::OK) << state.detail;
  EXPECT_NEAR(state.linear_x, 0.0, 1e-9);
  EXPECT_NEAR(state.linear_y, speed, 1e-9);
  EXPECT_NEAR(state.pose.x, 0.0, 1e-9);
  EXPECT_NEAR(state.pose.y, speed * 0.5, 1e-9);
}

TEST(Odometry, integrates_measured_rotation_about_the_base)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  std::vector<double> steer;
  std::vector<double> drive;
  for (const auto & module : config.modules) {
    // Rotation +omega about base: contact velocity (-omega*y, omega*x).
    steer.push_back(wrap_angle(std::atan2(module.x, -module.y)));
    drive.push_back(std::hypot(module.x, module.y) / config.wheel_radius);
  }
  const auto state = model.integrate(sample_with(config, steer, drive), 0.5);
  ASSERT_EQ(state.status, OdomStatus::OK) << state.detail;
  EXPECT_NEAR(state.linear_x, 0.0, 1e-9);
  EXPECT_NEAR(state.linear_y, 0.0, 1e-9);
  EXPECT_NEAR(state.angular_z, 1.0, 1e-9);
  EXPECT_NEAR(state.pose.x, 0.0, 1e-9);
  EXPECT_NEAR(state.pose.y, 0.0, 1e-9);
  EXPECT_NEAR(state.pose.yaw, 0.5, 1e-9);
}

TEST(Odometry, recovers_a_combined_twist_from_the_commands_it_produced)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const Twist twist{0.8, 0.2, 0.4};
  const auto commands = model.command(twist, zeros(4));
  ASSERT_TRUE(commands.accepted()) << commands.detail;
  std::vector<double> steer;
  std::vector<double> drive;
  for (const auto & command : commands.commands) {
    steer.push_back(command.steering_position);
    drive.push_back(command.drive_velocity);
  }
  const double dt = 0.25;
  const auto state = model.integrate(sample_with(config, steer, drive), dt);
  ASSERT_EQ(state.status, OdomStatus::OK) << state.detail;
  EXPECT_NEAR(state.linear_x, twist.linear_x, 1e-9);
  EXPECT_NEAR(state.linear_y, twist.linear_y, 1e-9);
  EXPECT_NEAR(state.angular_z, twist.angular_z, 1e-9);
  const double yaw_mid = 0.5 * twist.angular_z * dt;
  const double expected_x =
    (twist.linear_x * std::cos(yaw_mid) - twist.linear_y * std::sin(yaw_mid)) * dt;
  const double expected_y =
    (twist.linear_x * std::sin(yaw_mid) + twist.linear_y * std::cos(yaw_mid)) * dt;
  EXPECT_NEAR(state.pose.x, expected_x, 1e-9);
  EXPECT_NEAR(state.pose.y, expected_y, 1e-9);
  EXPECT_NEAR(state.pose.yaw, twist.angular_z * dt, 1e-9);
}

TEST(Odometry, uses_measured_state_and_never_the_command)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const auto command = model.command(Twist{1.2, 0.0, 0.0}, zeros(4));
  ASSERT_TRUE(command.accepted());
  // Measured wheels are still: the pose must not move just because a command
  // was produced.
  const auto still = model.integrate(sample_with(config, zeros(4), zeros(4)), 1.0);
  ASSERT_EQ(still.status, OdomStatus::OK) << still.detail;
  EXPECT_NEAR(still.pose.x, 0.0, 1e-12);
  EXPECT_NEAR(still.pose.y, 0.0, 1e-12);
  EXPECT_NEAR(still.linear_x, 0.0, 1e-12);

  // Measured motion differs from the old command: the measurement wins.
  const std::vector<double> steer(4, 0.5 * kPi);
  const std::vector<double> drive(4, 0.5 / config.wheel_radius);
  const auto moved = model.integrate(sample_with(config, steer, drive), 1.0);
  ASSERT_EQ(moved.status, OdomStatus::OK) << moved.detail;
  EXPECT_NEAR(moved.linear_x, 0.0, 1e-9);
  EXPECT_NEAR(moved.linear_y, 0.5, 1e-9);
  EXPECT_NEAR(moved.pose.y, 0.5, 1e-9);
}

TEST(Odometry, missing_or_invalid_joint_state_is_stale_and_does_not_move_pose)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  // Establish a non-zero pose first.
  const auto moved = model.integrate(
    sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius)), 1.0);
  ASSERT_EQ(moved.status, OdomStatus::OK);

  auto missing = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  missing.modules.erase(missing.modules.begin() + 1);
  auto state = model.integrate(missing, 1.0);
  EXPECT_EQ(state.status, OdomStatus::MISSING_JOINT_STATE);
  EXPECT_TRUE(state.stale);
  EXPECT_NEAR(state.pose.x, 1.0, 1e-12);
  EXPECT_DOUBLE_EQ(state.linear_x, 0.0);

  auto invalid = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  invalid.modules[2].valid = false;
  state = model.integrate(invalid, 1.0);
  EXPECT_EQ(state.status, OdomStatus::MISSING_JOINT_STATE);
  EXPECT_TRUE(state.stale);

  auto nan_value = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  nan_value.modules[0].drive_velocity = std::numeric_limits<double>::quiet_NaN();
  state = model.integrate(nan_value, 1.0);
  EXPECT_EQ(state.status, OdomStatus::MISSING_JOINT_STATE);
  EXPECT_TRUE(state.stale);

  auto unknown = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  unknown.modules[0].steer_joint = "not_a_joint";
  state = model.integrate(unknown, 1.0);
  EXPECT_EQ(state.status, OdomStatus::MISSING_JOINT_STATE);
  EXPECT_TRUE(state.stale);

  auto duplicate = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  duplicate.modules[1] = duplicate.modules[0];
  state = model.integrate(duplicate, 1.0);
  EXPECT_EQ(state.status, OdomStatus::MISSING_JOINT_STATE);
  EXPECT_TRUE(state.stale);

  auto wrong_count = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  wrong_count.modules.pop_back();
  state = model.integrate(wrong_count, 1.0);
  EXPECT_EQ(state.status, OdomStatus::MISSING_JOINT_STATE);
  EXPECT_TRUE(state.stale);
}

TEST(Odometry, stale_sample_is_refused_and_does_not_integrate_a_zero_twist)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const auto first = model.integrate(
    sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius), 0.0, 0.0), 1.0);
  ASSERT_EQ(first.status, OdomStatus::OK);

  const auto stale_sample = sample_with(
    config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius), 0.0, 0.21);
  const auto state = model.integrate(stale_sample, 1.0);
  EXPECT_EQ(state.status, OdomStatus::STALE_JOINT_STATE);
  EXPECT_TRUE(state.stale);
  EXPECT_NE(state.detail.find("exceeding state timeout"), std::string::npos);
  EXPECT_NEAR(state.pose.x, 1.0, 1e-12);

  // Exactly at the timeout is still inside the window.
  const auto boundary = sample_with(
    config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius), 0.0, 0.2);
  const auto accepted = model.integrate(boundary, 1.0);
  EXPECT_EQ(accepted.status, OdomStatus::OK);
  EXPECT_NEAR(accepted.pose.x, 2.0, 1e-9);

  // A timestamp from the future is not usable either.
  const auto future = sample_with(
    config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius), 0.5, 0.0);
  const auto ahead = model.integrate(future, 1.0);
  EXPECT_EQ(ahead.status, OdomStatus::STALE_JOINT_STATE);
  EXPECT_TRUE(ahead.stale);
}

TEST(Odometry, invalid_period_is_refused_without_moving)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const auto sample = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  for (double dt : {-1.0, std::numeric_limits<double>::quiet_NaN(), std::numeric_limits<double>::infinity()}) {
    const auto state = model.integrate(sample, dt);
    EXPECT_EQ(state.status, OdomStatus::INVALID_PERIOD);
    EXPECT_TRUE(state.stale);
    EXPECT_NEAR(state.pose.x, 0.0, 1e-12);
  }
  // dt == 0 resolves the twist but does not advance the pose.
  const auto zero = model.integrate(sample, 0.0);
  EXPECT_EQ(zero.status, OdomStatus::OK);
  EXPECT_NEAR(zero.linear_x, 1.0, 1e-9);
  EXPECT_NEAR(zero.pose.x, 0.0, 1e-12);
}

TEST(Odometry, reset_returns_to_the_origin_and_is_deterministic)
{
  const auto config = make_config();
  SteerDriveModel model(config);
  const auto sample = sample_with(config, zeros(4), std::vector<double>(4, 1.0 / config.wheel_radius));
  const auto first = model.integrate(sample, 1.0);
  ASSERT_EQ(first.status, OdomStatus::OK);
  model.reset_odometry();

  SteerDriveModel other(config);
  const auto second = other.integrate(sample, 1.0);
  ASSERT_EQ(second.status, OdomStatus::OK);
  EXPECT_NEAR(first.pose.x, second.pose.x, 0.0);
  EXPECT_NEAR(first.pose.y, second.pose.y, 0.0);
  EXPECT_NEAR(first.pose.yaw, second.pose.yaw, 0.0);
  EXPECT_NEAR(first.linear_x, second.linear_x, 0.0);
  EXPECT_NEAR(first.linear_y, second.linear_y, 0.0);
  EXPECT_NEAR(first.angular_z, second.angular_z, 0.0);

  const auto reset = model.integrate(sample, 1.0);
  EXPECT_NEAR(reset.pose.x, first.pose.x, 1e-12);
  EXPECT_NEAR(reset.pose.y, first.pose.y, 1e-12);
}

TEST(StatusStrings, are_stable_identifier_values)
{
  EXPECT_EQ(std::string(to_string(CommandStatus::OK)), "ok");
  EXPECT_EQ(std::string(to_string(CommandStatus::INVALID_COMMAND)), "invalid_command");
  EXPECT_EQ(std::string(to_string(CommandStatus::LIMIT_EXCEEDED)), "limit_exceeded");
  EXPECT_EQ(std::string(to_string(CommandStatus::STEER_LIMIT_EXCEEDED)), "steer_limit_exceeded");
  EXPECT_EQ(std::string(to_string(OdomStatus::OK)), "ok");
  EXPECT_EQ(std::string(to_string(OdomStatus::MISSING_JOINT_STATE)), "missing_joint_state");
  EXPECT_EQ(std::string(to_string(OdomStatus::STALE_JOINT_STATE)), "stale_joint_state");
  EXPECT_EQ(std::string(to_string(OdomStatus::GEOMETRY_DEGENERATE)), "geometry_degenerate");
  EXPECT_EQ(std::string(to_string(OdomStatus::INVALID_PERIOD)), "invalid_period");
}
